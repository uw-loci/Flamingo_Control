"""PSF analysis service: detect beads, fit Gaussians, report FWHM and sheet thickness.

Self-contained: numpy and scipy only. No imports from the rest of py2flamingo
and no Qt, so this module is independently testable and CLI-runnable.

Pipeline (per :meth:`PSFAnalysisService.analyze`):
  1. Smooth the volume and find local maxima above a threshold, with the
     suppression distance the same in micrometers along every axis.
  2. Reject beads whose crop window clips the volume edge, that have any
     detected neighbor within a minimum separation, or that saturated.
  3. Crop a window around each bead (a longer one along Z), subtract
     background, and take a 1-D intensity profile through the peak along X,
     Y and Z.
  4. Fit each profile with a 1-D Gaussian and report FWHM = 2.3548 sigma in
     micrometers. The Z value is the axial resolution (illumination x detection).
  5. Sum the bead's light in an XY square in every plane and fit that curve
     against Z: its FWHM is the light-sheet thickness at the bead.

Credit: steps 1-4 reimplement mesoSPIM-PSFanalysis / Sofroniew's ``psf`` (both
MIT); see ``NOTICE``. Difference: each axis is fit as an independent 1-D
profile through the peak (mesoSPIM fits a lateral 2-D Gaussian), keeping X, Y
and Z separate for Flamingo's anisotropic sampling.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from scipy import ndimage
from scipy.optimize import curve_fit

from py2flamingo.psf_analysis.models import (
    FWHM_PER_SIGMA,
    AxisFit,
    PSFBead,
    PSFResult,
)

logger = logging.getLogger(__name__)

# Axis index within a (z, y, x) volume for each named axis.
_AXIS_INDEX = {"z": 0, "y": 1, "x": 2}


@dataclass
class PSFSettings:
    """Parameters for :meth:`PSFAnalysisService.analyze`.

    Attributes:
        smooth_sigma_px: Gaussian smoothing sigma in XY pixels, applied before
            peak detection only (fits use the raw data). Scaled to the Z step
            along Z.
        threshold_rel: Detection threshold as a fraction of the smoothed
            volume's range above its minimum.
        threshold_abs: Absolute detection threshold; overrides ``threshold_rel``
            when set.
        min_distance_px: Minimum separation between detected peaks, in XY
            pixels; along Z the same physical distance is used.
        window_um: Full width (um) of the crop window in X and Y.
        axial_window_um: Full width (um) of the crop window in Z. A light-sheet
            axial profile is several um wide, so it needs a much longer window
            than the lateral one.
        min_separation_um: Reject a bead if another detected bead is closer than
            this (um), measured in physical space.
        max_beads: Cap on beads fitted (strongest first) to bound runtime.
        min_r_squared: Reject a bead whose X or Y fit is below this R².
        saturation_value: Intensity at which the camera saturates. None uses
            the maximum of an integer image's data type; float images are then
            not checked.
        sheet_window_um: Full width (um) of the XY square over which a bead's
            light is summed in each plane for the light-sheet thickness. Out of
            the detection focus a bead's light spreads, so this square must
            hold all of it at the ends of the axial window: at least
            axial_window_um * NA / sqrt(n**2 - NA**2) plus the lateral PSF.
        bead_diameter_um: Bead diameter, used to remove the bead's own size
            from the reported FWHM (see ``bead_corrected_fwhm``). None: no
            correction.
    """

    smooth_sigma_px: float = 1.0
    threshold_rel: float = 0.2
    threshold_abs: Optional[float] = None
    min_distance_px: int = 10
    window_um: float = 6.0
    axial_window_um: float = 30.0
    min_separation_um: float = 10.0
    max_beads: int = 200
    min_r_squared: float = 0.8
    saturation_value: Optional[float] = None
    sheet_window_um: float = 15.0
    bead_diameter_um: Optional[float] = None


def _gaussian(x: np.ndarray, amplitude: float, mu: float, sigma: float, offset: float):
    """1-D Gaussian: ``amplitude * exp(-(x-mu)^2 / (2 sigma^2)) + offset``."""
    return amplitude * np.exp(-((x - mu) ** 2) / (2.0 * sigma**2)) + offset


def _cut_off(fit: AxisFit, n_samples: int) -> bool:
    """True if the fitted center is within one FWHM of either end of the profile.

    A profile missing one of its sides (a bead near the first or last plane of
    a stack shorter than the window) still fits, but to the wrong width.
    """
    return fit.mu_px < fit.fwhm_px or (n_samples - 1 - fit.mu_px) < fit.fwhm_px


def _check_voxel_size(voxel_size_um) -> Tuple[float, float, float]:
    try:
        vz, vy, vx = (float(v) for v in voxel_size_um)
    except (TypeError, ValueError):
        raise ValueError(
            f"voxel size must be three numbers (z, y, x); got {voxel_size_um!r}"
        )
    for name, v in (("Z", vz), ("Y", vy), ("X", vx)):
        if not np.isfinite(v) or v <= 0:
            raise ValueError(
                f"voxel size along {name} must be a positive number of um; got {v}"
            )
    return vz, vy, vx


def _check_volume(volume) -> np.ndarray:
    """The volume as an array (memory-mapped data stays mapped), validated."""
    volume = np.asanyarray(volume)
    if volume.ndim != 3:
        raise ValueError(f"volume must be 3-D (Z, Y, X); got shape {volume.shape}")
    if volume.dtype == bool:
        raise ValueError(
            "volume is a true/false mask, not an intensity image; PSF analysis "
            "needs the recorded bead intensities"
        )
    if not (
        np.issubdtype(volume.dtype, np.integer)
        or np.issubdtype(volume.dtype, np.floating)
    ):
        raise ValueError(f"volume must hold real numbers; got dtype {volume.dtype}")
    if np.issubdtype(volume.dtype, np.floating):
        bad = ~np.isfinite(volume)
        if bad.any():
            fill = float(np.median(volume[~bad])) if (~bad).any() else 0.0
            logger.warning(
                "Replacing %d non-finite voxels with the median %g",
                int(bad.sum()),
                fill,
            )
            volume = np.where(bad, fill, volume)
    return volume


class PSFAnalysisService:
    """Runs bead detection + Gaussian PSF fitting on a single 3-D volume."""

    def analyze(
        self,
        volume: np.ndarray,
        voxel_size_um: Tuple[float, float, float],
        settings: Optional[PSFSettings] = None,
    ) -> PSFResult:
        """Detect beads in ``volume`` and fit a PSF to each.

        Args:
            volume: 3-D array ``(Z, Y, X)`` of any integer or float type; a
                memory-mapped array is read only where needed. A single-plane
                stack ``(1, Y, X)`` is allowed; the Z fit is skipped.
            voxel_size_um: ``(z, y, x)`` voxel size in micrometers, all > 0.
            settings: :class:`PSFSettings`; defaults used when None.

        Returns:
            :class:`PSFResult` with one :class:`PSFBead` per detected bead.

        Raises:
            ValueError: the volume is not a 3-D intensity image, or a voxel size
                is not a positive number.
        """
        settings = settings or PSFSettings()
        vz, vy, vx = _check_voxel_size(voxel_size_um)
        volume = _check_volume(volume)
        saturation = settings.saturation_value
        if saturation is None and np.issubdtype(volume.dtype, np.integer):
            saturation = float(np.iinfo(volume.dtype).max)

        candidates = self._detect_beads(volume, (vz, vy, vx), settings)
        n_detected = len(candidates)
        logger.info("Detected %d candidate beads", n_detected)
        centers = candidates
        if len(candidates) > settings.max_beads:
            # Fit the brightest; crowding still counts every candidate.
            peak = volume[tuple(candidates.T)].astype(np.float64)
            centers = candidates[np.argsort(peak)[::-1][: settings.max_beads]]

        half_win = self._half_window_voxels((vz, vy, vx), settings)

        beads: List[PSFBead] = []
        for bead_id, center in enumerate(centers):
            reject = self._edge_or_crowded_reason(
                center,
                candidates,
                volume.shape,
                half_win,
                (vz, vy, vx),
                settings.min_separation_um,
            )
            if reject is None and saturation is not None:
                if self._is_saturated(volume, center, saturation):
                    reject = "saturated"
            if reject is not None:
                beads.append(
                    PSFBead(
                        bead_id,
                        tuple(float(c) for c in center),
                        accepted=False,
                        reject_reason=reject,
                    )
                )
                continue
            bead = self._fit_bead(
                volume, bead_id, center, half_win, (vz, vy, vx), settings
            )
            self._measure_sheet(
                bead, volume, center, candidates, half_win, (vz, vy, vx), settings
            )
            if bead.accepted:
                self._measure_focus(bead, volume, center, half_win, (vz, vy, vx))
            beads.append(bead)

        return PSFResult(
            beads=beads,
            voxel_size_um=(vz, vy, vx),
            n_detected=n_detected,
            bead_diameter_um=settings.bead_diameter_um,
        )

    # ------------------------------------------------------------------ detect
    @staticmethod
    def _footprint(voxel_size_um, settings: PSFSettings) -> Tuple[int, int, int]:
        """Peak-suppression box (z, y, x) in voxels: one physical distance."""
        vz, vy, vx = voxel_size_um
        md = max(1, int(settings.min_distance_px))
        dist_um = md * min(vy, vx)
        return tuple(2 * max(0, int(round(dist_um / v))) + 1 for v in (vz, vy, vx))  # type: ignore[return-value]

    def _detect_beads(
        self,
        volume: np.ndarray,
        voxel_size_um: Tuple[float, float, float],
        settings: PSFSettings,
    ) -> np.ndarray:
        """Bead centers as an (N, 3) array of (z, y, x) voxel indices.

        A voxel is a candidate when it is the maximum of the smoothed volume
        within the footprint and above the threshold; flat tops (a saturated
        bead) give one candidate, not several.
        """
        vz, vy, vx = voxel_size_um
        s = float(settings.smooth_sigma_px)
        sigma = (s * min(vy, vx) / vz, s * min(vy, vx) / vy, s * min(vy, vx) / vx)
        if s > 0:
            smoothed = ndimage.gaussian_filter(volume, sigma=sigma, output=np.float32)
        else:
            smoothed = np.asarray(volume, dtype=np.float32)

        if settings.threshold_abs is not None:
            threshold = float(settings.threshold_abs)
        else:
            vmin, vmax = float(smoothed.min()), float(smoothed.max())
            if vmax <= vmin:
                return np.empty((0, 3), dtype=np.intp)
            threshold = vmin + settings.threshold_rel * (vmax - vmin)

        fz, fy, fx = self._footprint(voxel_size_um, settings)
        peaks = self._local_maxima(smoothed, threshold, (fz, fy, fx))
        if len(peaks) == 0:
            return np.empty((0, 3), dtype=np.intp)
        return self._one_per_footprint(peaks, smoothed, (fz, fy, fx))

    @staticmethod
    def _local_maxima(smoothed: np.ndarray, threshold: float, footprint) -> np.ndarray:
        """Voxels above ``threshold`` equal to the maximum within ``footprint``.

        Works block by block and only on blocks holding a voxel above the
        threshold, each padded by half the footprint so the result is the same
        as one maximum filter over the whole volume. Sparse bead stacks touch
        a few small blocks; a dense stack is covered block by block, so the
        working memory stays one padded block.
        """
        fz, fy, fx = footprint
        half = (fz // 2, fy // 2, fx // 2)
        nz, ny, nx = smoothed.shape
        block = (max(16, 2 * fz), max(128, 2 * fy), max(128, 2 * fx))
        grid = tuple(-(-n // b) for n, b in zip(smoothed.shape, block))

        # Which blocks hold a voxel above the threshold, one Z band at a time.
        occupied = np.zeros(grid, dtype=bool)
        for gz in range(grid[0]):
            band = smoothed[gz * block[0] : (gz + 1) * block[0]] > threshold
            if not band.any():
                continue
            ys, xs = np.nonzero(band.any(axis=0))
            occupied[gz, ys // block[1], xs // block[2]] = True

        found = []
        for gz, gy, gx in zip(*np.nonzero(occupied)):
            core = [
                (g * b, min(n, (g + 1) * b))
                for g, b, n in zip((gz, gy, gx), block, smoothed.shape)
            ]
            lo = [max(0, c0 - h) for (c0, _), h in zip(core, half)]
            hi = [min(n, c1 + h) for (_, c1), h, n in zip(core, half, smoothed.shape)]
            sub = smoothed[lo[0] : hi[0], lo[1] : hi[1], lo[2] : hi[2]]
            local_max = ndimage.maximum_filter(sub, size=footprint, mode="nearest")
            cs = tuple(slice(c0 - l, c1 - l) for (c0, c1), l in zip(core, lo))
            hit = (sub[cs] == local_max[cs]) & (sub[cs] > threshold)
            pts = np.argwhere(hit)
            if len(pts):
                found.append(pts + np.array([c0 for c0, _ in core]))
        if not found:
            return np.empty((0, 3), dtype=np.intp)
        return np.concatenate(found)

    @staticmethod
    def _one_per_footprint(
        peaks: np.ndarray, smoothed: np.ndarray, footprint
    ) -> np.ndarray:
        """Brightest first, dropping any peak inside a kept one's box.

        Merges the several equal maxima of a flat top (a saturated bead).
        """
        from scipy.spatial import cKDTree

        half = np.array([f // 2 for f in footprint], dtype=float)
        order = np.argsort(smoothed[tuple(peaks.T)])[::-1]
        peaks = peaks[order]
        # Scale so the box becomes the unit cube in the max (Chebyshev) norm;
        # an axis with no extent only matches the same index.
        scaled = peaks / np.where(half > 0, half, 0.5)
        tree = cKDTree(scaled)
        suppressed = np.zeros(len(peaks), dtype=bool)
        keep = []
        for i in range(len(peaks)):
            if suppressed[i]:
                continue
            keep.append(i)
            suppressed[tree.query_ball_point(scaled[i], r=1.0, p=np.inf)] = True
        return peaks[keep].astype(np.intp).reshape(-1, 3)

    @staticmethod
    def _half_window_voxels(
        voxel_size_um: Tuple[float, float, float], settings: PSFSettings
    ) -> Tuple[int, int, int]:
        """Half crop window per axis in voxels (>=3 for fit support)."""
        widths = (settings.axial_window_um, settings.window_um, settings.window_um)
        return tuple(
            max(3, int(round((w / 2.0) / v))) for w, v in zip(widths, voxel_size_um)
        )  # type: ignore[return-value]

    @staticmethod
    def _is_saturated(volume: np.ndarray, center, saturation: float) -> bool:
        """True if any voxel within one voxel of the peak reached saturation."""
        sl = tuple(
            slice(max(0, int(c) - 1), min(n, int(c) + 2))
            for c, n in zip(center, volume.shape)
        )
        return bool(np.any(np.asarray(volume[sl]) >= saturation))

    @staticmethod
    def _edge_or_crowded_reason(
        center: np.ndarray,
        all_centers: np.ndarray,
        shape: Tuple[int, int, int],
        half_win: Tuple[int, int, int],
        voxel_size_um: Tuple[float, float, float],
        min_separation_um: float,
    ) -> Optional[str]:
        """Return a rejection reason, or None if the bead is usable.

        A bead is rejected if its crop window would clip the volume edge, or if
        another detected bead lies within ``min_separation_um`` (physical).

        An axis whose full window cannot fit in the volume at all (a stack too
        thin in Z for the requested window) is not an edge failure: the crop is
        clamped and that axis's fit is skipped instead. This lets thin stacks
        still yield lateral (X/Y) FWHM.
        """
        for axis in range(3):
            half = half_win[axis]
            if (2 * half + 1) > shape[axis]:
                continue  # window can't fit this axis; clamp + skip, don't reject
            lo = center[axis] - half
            hi = center[axis] + half
            if lo < 0 or hi >= shape[axis]:
                return "edge"

        # Physical distance to the nearest OTHER bead.
        scale = np.asarray(voxel_size_um, dtype=float)
        deltas = (all_centers - center) * scale
        dist = np.linalg.norm(deltas, axis=1)
        dist[dist == 0] = np.inf  # skip self
        if np.any(dist < min_separation_um):
            return "crowded"
        return None

    # --------------------------------------------------------------------- fit
    def _fit_bead(
        self,
        volume: np.ndarray,
        bead_id: int,
        center: np.ndarray,
        half_win: Tuple[int, int, int],
        voxel_size_um: Tuple[float, float, float],
        settings: PSFSettings,
    ) -> PSFBead:
        """Crop around a bead, subtract background, fit X/Y/Z profiles."""
        zc, yc, xc = (int(c) for c in center)
        # Clamp the window to the volume so a too-thin axis (e.g. few Z planes)
        # is truncated rather than indexing out of bounds. Lateral axes for an
        # accepted bead fit fully, so clamping is a no-op there.
        sl = tuple(
            slice(
                max(0, int(center[a]) - half_win[a]),
                min(volume.shape[a], int(center[a]) + half_win[a] + 1),
            )
            for a in range(3)
        )
        crop = np.asarray(volume[sl], dtype=np.float64)

        # Background = mean of the 8 corner voxels (as in the reference); then a
        # non-negative, background-subtracted crop for stable fitting.
        background = float(
            np.mean(
                [
                    crop[0, 0, 0],
                    crop[0, 0, -1],
                    crop[0, -1, 0],
                    crop[0, -1, -1],
                    crop[-1, 0, 0],
                    crop[-1, 0, -1],
                    crop[-1, -1, 0],
                    crop[-1, -1, -1],
                ]
            )
        )
        crop_bs = np.clip(crop - background, 0.0, None)

        # Peak inside the crop (re-find on the background-subtracted data).
        pk = np.unravel_index(int(np.argmax(crop_bs)), crop_bs.shape)

        bead = PSFBead(
            bead_id=bead_id, centroid_voxel=(float(zc), float(yc), float(xc))
        )
        n_planes = volume.shape[0]
        for axis_name, axis in _AXIS_INDEX.items():
            if axis == 0 and n_planes < 5:
                # Not enough Z planes to fit an axial profile meaningfully.
                continue
            # 1-D line profile through the peak along this axis.
            idx: List[object] = list(pk)
            idx[axis] = slice(None)
            profile = crop_bs[tuple(idx)].astype(np.float64)
            if profile.size < 4:
                continue
            fit = self._fit_axis(profile, voxel_size_um[axis])
            if fit is not None and axis == 0 and _cut_off(fit, profile.size):
                bead.notes.append("Z profile cut off by the end of the stack")
                continue
            if fit is not None:
                bead.fits[axis_name] = fit

        # Quality gate: require valid lateral fits; flag low-R² fits.
        self._apply_quality_gate(bead, settings)
        return bead

    # ------------------------------------------------------------------ focus
    def _measure_focus(self, bead, volume, center, half_win, voxel_size_um) -> None:
        """Lateral FWHM of X and Y at each one's own sharpest plane.

        In every plane where the bead is bright, fit the X profile through the
        bead's row and the Y profile through its column; then fit
        ``w0 * sqrt(1 + ((z - zf) / zd)**2)`` to FWHM against Z for each axis.
        ``w0`` is that axis's in-focus FWHM and ``zf`` its focal plane, so an
        astigmatic system shows different ``zf`` for X and Y.
        """
        vz, vy, vx = voxel_size_um
        zc, yc, xc = (int(c) for c in center)
        hz, hy, hx = half_win
        z0, z1 = max(0, zc - hz), min(volume.shape[0], zc + hz + 1)
        y0, y1 = max(0, yc - hy), min(volume.shape[1], yc + hy + 1)
        x0, x1 = max(0, xc - hx), min(volume.shape[2], xc + hx + 1)
        box = np.asarray(volume[z0:z1, y0:y1, x0:x1], dtype=np.float64)
        if box.shape[0] < 7:
            return
        row = box[:, yc - y0, :]
        col = box[:, :, xc - x0]
        peak = np.maximum(
            row.max(axis=1) - np.median(row, axis=1),
            col.max(axis=1) - np.median(col, axis=1),
        )
        bright = peak >= 0.25 * peak.max()
        for name, lines, scale in (("x", row, vx), ("y", col, vy)):
            zs, widths = [], []
            for i in np.nonzero(bright)[0]:
                fit = self._fit_axis(lines[i], scale)
                if fit is not None and fit.r_squared >= 0.8:
                    zs.append((z0 + i) * vz)
                    widths.append(fit.fwhm_um)
            if len(zs) < 5:
                continue
            zs_a, w_a = np.asarray(zs), np.asarray(widths)
            i_min = int(np.argmin(w_a))
            span = float(zs_a.max() - zs_a.min())
            try:
                popt, _ = curve_fit(
                    lambda z, w0, zf, zd: w0 * np.sqrt(1.0 + ((z - zf) / zd) ** 2),
                    zs_a,
                    w_a,
                    p0=[float(w_a[i_min]), float(zs_a[i_min]), span / 4 or vz],
                    bounds=(
                        [0.0, zs_a.min() - span, vz / 4],
                        [w_a.max() * 2, zs_a.max() + span, span * 20 + vz],
                    ),
                    maxfev=5000,
                )
                w0, zf = float(popt[0]), float(popt[1])
                if not (zs_a.min() <= zf <= zs_a.max()):
                    continue  # focus outside the planes measured
            except (RuntimeError, ValueError):
                continue
            setattr(bead, f"focus_fwhm_{name}_um", w0)
            setattr(bead, f"focus_z_{name}_um", zf)

    # ------------------------------------------------------------------ sheet
    def _measure_sheet(
        self,
        bead: PSFBead,
        volume: np.ndarray,
        center,
        candidates: np.ndarray,
        half_win: Tuple[int, int, int],
        voxel_size_um: Tuple[float, float, float],
        settings: PSFSettings,
    ) -> None:
        """Light-sheet thickness at this bead: its summed light against Z.

        Each plane's light inside an XY square around the bead is summed after
        subtracting that plane's background (the median of a two-pixel ring
        around the square). Defocus spreads a bead's light but does not remove
        it, so with a large enough square the summed curve follows the
        illumination alone; its FWHM is the sheet thickness. Sets
        ``bead.sheet`` and, when the number should not be trusted,
        ``bead.sheet_flag``.
        """
        if volume.shape[0] < 5:
            return
        vz, vy, vx = voxel_size_um
        zc, yc, xc = (int(c) for c in center)
        hz = half_win[0]
        z0, z1 = max(0, zc - hz), min(volume.shape[0], zc + hz + 1)

        def summed_fit(width_um):
            """(fit, ry, rx) for an XY square of this width, or None at the edge."""
            ry = max(3, int(round(width_um / 2.0 / vy)))
            rx = max(3, int(round(width_um / 2.0 / vx)))
            ring = 2
            y0, y1 = yc - ry - ring, yc + ry + ring + 1
            x0, x1 = xc - rx - ring, xc + rx + ring + 1
            if y0 < 0 or x0 < 0 or y1 > volume.shape[1] or x1 > volume.shape[2]:
                return None
            box = np.asarray(volume[z0:z1, y0:y1, x0:x1], dtype=np.float64)
            inner = np.zeros(box.shape[1:], dtype=bool)
            inner[ring:-ring, ring:-ring] = True
            background = np.median(box[:, ~inner], axis=1)
            summed = box[:, inner].sum(axis=1) - background * inner.sum()
            return self._fit_axis(summed, vz), ry + ring, rx + ring

        main = summed_fit(settings.sheet_window_um)
        if main is None:
            bead.sheet_flag = "summing window crosses the image edge"
            return
        fit, ry, rx = main
        if fit is None:
            bead.sheet_flag = "fit failed"
            return
        bead.sheet = fit
        if _cut_off(fit, z1 - z0):
            bead.sheet_flag = "cut off by the end of the stack"
            return

        # Another bead inside the summing box adds its light to this curve.
        others = candidates[np.any(candidates != np.asarray(center), axis=1)]
        if len(others):
            inside = (
                (np.abs(others[:, 1] - yc) <= ry)
                & (np.abs(others[:, 2] - xc) <= rx)
                & (np.abs(others[:, 0] - zc) <= hz)
            )
            if inside.any():
                bead.sheet_flag = "another bead inside the summing window"
                return
        # A square too small for the defocused light cuts the curve's tails and
        # makes it narrower; summed over a larger square it then widens.
        wider = summed_fit(1.5 * settings.sheet_window_um)
        wfit = wider[0] if wider is not None else None
        if wfit is not None and wfit.r_squared >= settings.min_r_squared:
            # Growth counts only beyond what noise in the two fits explains.
            errs = [e for e in (fit.fwhm_err_um, wfit.fwhm_err_um) if e is not None]
            noise = 2.0 * float(np.sqrt(sum(e * e for e in errs))) if errs else 0.0
            if wfit.fwhm_um - fit.fwhm_um > max(0.05 * fit.fwhm_um, noise):
                bead.sheet_flag = (
                    f"summing window too small: {fit.fwhm_um:.2f} um grows to "
                    f"{wfit.fwhm_um:.2f} um over a 1.5x larger square"
                )
                return
        axial = bead.fits.get("z")
        if axial is not None and fit.fwhm_um < 0.95 * axial.fwhm_um:
            # Illumination x detection is narrower than illumination alone, so
            # the summed curve can never be narrower than the axial PSF.
            bead.sheet_flag = (
                "narrower than the axial PSF: the summing window is too small "
                "or the background is uneven"
            )
            return
        if fit.fwhm_px < 5.0:
            bead.sheet_flag = (
                f"undersampled: {fit.fwhm_px:.1f} Z planes across the FWHM (5 needed)"
            )
            return
        if fit.r_squared < settings.min_r_squared:
            bead.sheet_flag = f"poor fit (R² {fit.r_squared:.2f})"

    @staticmethod
    def _fit_axis(profile: np.ndarray, scale_um: float) -> Optional[AxisFit]:
        """Fit a 1-D Gaussian to one profile; return None if the fit fails."""
        x = np.arange(profile.size, dtype=np.float64)
        amp0 = float(profile.max() - profile.min())
        if amp0 <= 0:
            return None
        mu0 = float(np.argmax(profile))
        # Initial sigma from second moment of the (non-negative) profile.
        w = np.clip(profile - profile.min(), 0, None)
        if w.sum() > 0:
            sigma0 = float(np.sqrt(np.sum(w * (x - mu0) ** 2) / np.sum(w)))
        else:
            sigma0 = profile.size / 6.0
        sigma0 = max(sigma0, 0.75)
        p0 = [amp0, mu0, sigma0, float(profile.min())]
        try:
            popt, pcov = curve_fit(
                _gaussian,
                x,
                profile,
                p0=p0,
                maxfev=5000,
                bounds=(
                    [0.0, 0.0, 0.25, -np.inf],
                    [np.inf, float(profile.size - 1), float(profile.size), np.inf],
                ),
            )
        except (RuntimeError, ValueError) as exc:
            logger.debug("Gaussian fit failed: %s", exc)
            return None

        amplitude, mu, sigma, offset = (float(v) for v in popt)
        fit_curve = _gaussian(x, *popt)
        ss_res = float(np.sum((profile - fit_curve) ** 2))
        ss_tot = float(np.sum((profile - np.mean(profile)) ** 2))
        r_squared = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
        fwhm_um = FWHM_PER_SIGMA * sigma * float(scale_um)
        var_sigma = float(pcov[2, 2]) if np.all(np.isfinite(pcov)) else np.nan
        fwhm_err = (
            FWHM_PER_SIGMA * float(np.sqrt(var_sigma)) * float(scale_um)
            if var_sigma >= 0
            else None
        )
        return AxisFit(
            amplitude=amplitude,
            mu_px=mu,
            sigma_px=sigma,
            offset=offset,
            fwhm_um=fwhm_um,
            r_squared=r_squared,
            coords_px=x,
            profile=profile,
            fit_curve=fit_curve,
            fwhm_err_um=fwhm_err,
        )

    @staticmethod
    def _apply_quality_gate(bead: PSFBead, settings: PSFSettings) -> None:
        """Mark a bead rejected when its lateral fits are missing or poor.

        Also notes any axis sampled with fewer than 3 samples across its FWHM,
        where a Gaussian fit is no longer reliable.
        """
        for axis, fit in bead.fits.items():
            if fit.fwhm_px < 3.0:
                bead.notes.append(
                    f"{axis.upper()} undersampled ({fit.fwhm_px:.1f} samples across the FWHM)"
                )
        if "x" not in bead.fits or "y" not in bead.fits:
            bead.accepted = False
            bead.reject_reason = "fit-failed"
            return
        poor = [
            axis
            for axis, fit in bead.fits.items()
            if fit.r_squared < settings.min_r_squared
        ]
        if "x" in poor or "y" in poor:
            bead.accepted = False
            bead.reject_reason = "low-r2"
