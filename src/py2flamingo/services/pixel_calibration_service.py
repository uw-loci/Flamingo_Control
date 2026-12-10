"""XY pixel-size calibration service (MicroManager-style).

Measures the true sample-plane pixel size empirically instead of trusting the
objective magnification the scope reports. The stage is moved by known deltas
and the resulting image-content shift is measured by phase cross-correlation;
a stage->pixel linear map is then fit, whose scale gives the X/Y pixel size and
whose rotation gives the camera-vs-stage tilt.

The class is split so the math is testable without hardware:

* :meth:`measure_shift` — cross-correlation shift between two frames.
* :meth:`fit_calibration` — fit + decompose a list of stage/shift measurements.
* :meth:`run_sweep` — orchestrate an automated sweep; takes *callables*
  (``move_relative``/``get_position``/``grab_frame``) so it is decoupled from
  the controllers and can be driven by fakes in tests.
* persistence (:meth:`save` / :meth:`load`) and config patching
  (:meth:`propose_config_patch` / :meth:`apply_config_patch`).

Z calibration is intentionally out of scope (deferred); see ``calibrate_z``.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

from py2flamingo.models.data.pixel_calibration_models import (
    CalibrationMove,
    PixelCalibration,
)

logger = logging.getLogger(__name__)

_DEFAULT_CROP = 1024


class PixelCalibrationService:
    """Measure, persist, and apply an XY pixel-size calibration."""

    def __init__(self, calibration_file: Optional[str] = None):
        if calibration_file is None:
            # Per microscope. Writes ALWAYS go to this scope's own file, so
            # calibrating on one instrument can no longer overwrite another's
            # measurement — with one shared file, switching back left the other
            # scope permanently blocked on a stale_calibration it could not
            # resolve without re-measuring. Reads fall back to the shared
            # pre-split file until this scope has written its own.
            from py2flamingo.configs.config_loader import (
                scoped_settings_read_path,
                scoped_settings_write_path,
            )

            self._file = scoped_settings_write_path("pixel_calibration.json")
            self._read_file = scoped_settings_read_path("pixel_calibration.json")
        else:
            self._file = Path(calibration_file)
            self._read_file = self._file
        self._calibration: Optional[PixelCalibration] = None
        self.load()

    # ================================================================
    # Shift measurement
    # ================================================================

    @staticmethod
    def _prep(frame: np.ndarray, crop: int) -> np.ndarray:
        """Center-crop to a square, float-convert, and apply a Hann window.

        The window suppresses edge artifacts that otherwise bias FFT-based
        phase correlation. Multi-plane frames are averaged to 2-D.
        """
        arr = np.asarray(frame)
        if arr.ndim > 2:
            arr = arr.reshape(-1, *arr.shape[-2:]).mean(axis=0)
        arr = arr.astype(np.float64)
        h, w = arr.shape
        side = min(crop, h, w)
        cy, cx = h // 2, w // 2
        half = side // 2
        arr = arr[cy - half : cy + half, cx - half : cx + half]
        if arr.shape[0] < 4 or arr.shape[1] < 4:
            return arr
        win = np.outer(np.hanning(arr.shape[0]), np.hanning(arr.shape[1]))
        arr = arr - float(arr.mean())
        return arr * win

    @classmethod
    def measure_shift(
        cls,
        reference: np.ndarray,
        moved: np.ndarray,
        crop: int = _DEFAULT_CROP,
    ) -> Tuple[float, float, float]:
        """Measure the image-content shift between two frames.

        Returns ``(shift_x_px, shift_y_px, quality)`` where shift is the
        displacement of content in ``moved`` relative to ``reference`` (image
        X, image Y) and ``quality`` is a [0, 1] confidence (higher is better).
        """
        ref = cls._prep(reference, crop)
        mov = cls._prep(moved, crop)
        if ref.shape != mov.shape or ref.size == 0:
            return 0.0, 0.0, 0.0

        # Prefer scikit-image's sub-pixel phase correlation; fall back to a
        # plain FFT cross-correlation (integer-pixel) when it's unavailable.
        try:
            from skimage.registration import phase_cross_correlation

            # normalization=None (classic cross-correlation) is far more robust
            # than the default phase normalization for textured microscope
            # images; 'error' is the normalized RMS (0 = perfect).
            try:
                shift, error, _ = phase_cross_correlation(
                    ref, mov, upsample_factor=100, normalization=None
                )
            except TypeError:  # older skimage without the kwarg
                shift, error, _ = phase_cross_correlation(ref, mov, upsample_factor=100)
            dy, dx = float(shift[0]), float(shift[1])
            # skimage's `error` (normalization=None) is sqrt(1 - NCC^2), where NCC
            # is the normalized cross-correlation at the detected shift. Report NCC
            # itself as the quality: the standard, interpretable match confidence.
            # The old `1 - error` was far too pessimistic on real data — a perfectly
            # good NCC≈0.66 match scored only 0.25 and was dropped by a 0.3 cutoff,
            # which made every move on a real (brain-edge) sample fail.
            quality = float(np.sqrt(max(0.0, 1.0 - float(error) * float(error))))
        except Exception:
            dy, dx, quality = cls._fft_cross_correlation(ref, mov)

        # skimage returns the shift to register `moved` onto `reference`; negate
        # so the sign matches "how far content in `moved` has moved".
        return -dx, -dy, quality

    @staticmethod
    def _fft_cross_correlation(
        ref: np.ndarray, mov: np.ndarray
    ) -> Tuple[float, float, float]:
        """Integer-pixel shift via FFT cross-correlation.

        Shift is located from the phase-correlation peak (sharp, unambiguous);
        quality is the normalized cross-correlation coefficient (NCC, 0..1) at
        that shift, to match the skimage path's metric.
        """
        f = np.fft.fft2(ref)
        g = np.fft.fft2(mov)
        cross = f * np.conj(g)
        # Phase correlation (whitened) for a sharp peak -> shift.
        phase = cross / (np.abs(cross) + 1e-12)
        pcorr = np.fft.ifft2(phase).real
        peak = np.unravel_index(int(np.argmax(pcorr)), pcorr.shape)
        h, w = pcorr.shape
        dy = peak[0] if peak[0] <= h // 2 else peak[0] - h
        dx = peak[1] if peak[1] <= w // 2 else peak[1] - w
        # NCC at the detected shift = (un-whitened cross-correlation peak) /
        # (||ref|| * ||mov||). Frames are mean-subtracted in _prep, so this is the
        # Pearson correlation coefficient.
        cc = np.fft.ifft2(cross).real
        denom = float(np.linalg.norm(ref) * np.linalg.norm(mov)) or 1e-12
        quality = float(np.clip(cc[peak] / denom, 0.0, 1.0))
        return float(dy), float(dx), quality

    # ================================================================
    # Feature tracking (predicted-displacement measurement, MM-style)
    # ================================================================

    @staticmethod
    def _pow2_le(n: int) -> int:
        """Largest power of two <= n (>= 1)."""
        if n < 1:
            return 1
        return 1 << int(np.floor(np.log2(n)))

    @staticmethod
    def _to_2d(frame: np.ndarray) -> np.ndarray:
        arr = np.asarray(frame)
        if arr.ndim > 2:
            arr = arr.reshape(-1, *arr.shape[-2:]).mean(axis=0)
        return arr.astype(np.float64)

    @classmethod
    def _center_patch(cls, frame: np.ndarray, side: int) -> np.ndarray:
        """Raw (un-windowed) centered ``side``x``side`` crop of ``frame``."""
        arr = cls._to_2d(frame)
        h, w = arr.shape
        half = side // 2
        cy, cx = h // 2, w // 2
        return arr[cy - half : cy + half, cx - half : cx + half]

    @classmethod
    def measure_shift_tracked(
        cls,
        reference_patch: np.ndarray,
        moved: np.ndarray,
        predicted: Tuple[float, float],
        side: int,
    ) -> Optional[Tuple[float, float, float]]:
        """Measure a large image shift by tracking, MicroManager-style.

        A direct full-frame cross-correlation degrades badly once the two frames
        overlap by much less than ~half, so a single big stage move gives a noisy
        pixel shift even though its long lever arm *should* give the most precise
        pixel size. MicroManager's trick (``AutomaticCalibrationThread``) is to
        **predict** the displacement, crop the moved frame in a small box centered
        on the *predicted* feature location, and cross-correlate only that box
        against the reference patch — so every correlation measures a near-zero
        *residual* in the accurate sub-pixel regime, no matter how far the stage
        moved.

        Args:
            reference_patch: ``side``x``side`` patch from the origin frame
                (:meth:`_center_patch`).
            moved: the full frame after the move.
            predicted: predicted content shift ``(su, sv)`` in px (image x, y),
                from a rough calibration applied to the actual stage delta.
            side: search-box / patch size (px).

        Returns ``(shift_x_px, shift_y_px, quality)`` for the *total* shift, or
        ``None`` if the predicted box would fall outside the frame.
        """
        arr = cls._to_2d(moved)
        h, w = arr.shape
        half = side // 2
        cy, cx = h // 2, w // 2
        off_u = int(round(predicted[0]))
        off_v = int(round(predicted[1]))
        y0, x0 = cy + off_v - half, cx + off_u - half
        if y0 < 0 or x0 < 0 or y0 + side > h or x0 + side > w:
            return None
        box = arr[y0 : y0 + side, x0 : x0 + side]
        su_r, sv_r, q = cls.measure_shift(reference_patch, box, crop=side)
        return off_u + su_r, off_v + sv_r, q

    # ================================================================
    # Fit
    # ================================================================

    @staticmethod
    def _solve_map(
        D: np.ndarray, S: np.ndarray, weights: Optional[np.ndarray] = None
    ) -> np.ndarray:
        """Least-squares 2x2 stage->pixel map M (px/mm) for ``S = D @ M^T``.

        ``weights`` (one non-negative scalar per move) lets precise, long-lever
        moves dominate the fit; ``None`` is an ordinary unweighted solve.

        Raises ValueError if the moves are collinear (rank-deficient) or the
        resulting map is singular.
        """
        if np.linalg.matrix_rank(D, tol=1e-9) < 2:
            raise ValueError(
                "Stage moves are collinear; need moves along two independent "
                "directions (e.g. X and Y) to solve the 2-D map."
            )
        if weights is not None:
            rw = np.sqrt(np.clip(np.asarray(weights, dtype=np.float64), 0.0, None))
            rw = rw.reshape(-1, 1)
            Dw, Sw = D * rw, S * rw
        else:
            Dw, Sw = D, S
        mt, *_ = np.linalg.lstsq(Dw, Sw, rcond=None)
        M = mt.T
        if abs(np.linalg.det(M)) < 1e-12:
            raise ValueError("Degenerate fit (singular map); check measurements.")
        return M

    @staticmethod
    def _per_move_residuals(D: np.ndarray, S: np.ndarray, M: np.ndarray) -> np.ndarray:
        """Per-move residual magnitude (px) of predicted vs measured shift."""
        pred = D @ M.T
        return np.sqrt(np.sum((pred - S) ** 2, axis=1))

    @staticmethod
    def fit_calibration(
        moves: Sequence[CalibrationMove],
        image_width: int,
        image_height: int,
        magnification: Optional[float] = None,
        timestamp: Optional[str] = None,
        reject_residual_px: Optional[float] = None,
    ) -> PixelCalibration:
        """Fit a 2x2 stage->pixel map (px/mm) through the origin and decompose.

        Requires >= 2 non-collinear moves. Solves ``S = D @ M^T`` in a
        least-squares sense (D = stage deltas mm, S = pixel shifts), then
        derives X/Y pixel size, rotation, shear, and the RMS residual.

        The final solve is **weighted by displacement magnitude x quality** so a
        long, clean move (large lever arm -> precise pixel size) dominates over a
        short or noisy one — short moves carry the same sub-pixel measurement
        error spread over a much smaller shift, so they are far less informative
        and weighting them equally just adds variance.

        Two layers of outlier handling:

        * **MAD trim** — a single bad step (e.g. an edge-parallel "aperture
          problem" move that slipped past the quality cutoff) can skew the whole
          fit, so when there is redundancy we iteratively drop the worst-fitting
          move while it is a clear outlier (robust MAD test + an absolute floor)
          and at least 3 moves remain.
        * **Residual rejection** — when ``reject_residual_px`` is given (the
          two-stage sweep passes it), additionally drop any move whose residual
          exceeds that absolute threshold, MicroManager-style (its
          ``generateAffineTransformFromPointPairs`` rejects pairs over ~5 px).
        """
        if len(moves) < 2:
            raise ValueError(f"Need >= 2 moves to fit, have {len(moves)}")

        moves = list(moves)
        D_all = np.array([[m.dx_mm, m.dy_mm] for m in moves], dtype=np.float64)
        S_all = np.array(
            [[m.shift_x_px, m.shift_y_px] for m in moves], dtype=np.float64
        )

        # Iteratively trim outliers. Keep >= 3 points (so the fit stays
        # over-determined); never trim below that or break non-collinearity.
        idx = list(range(len(moves)))
        while len(idx) > 3:
            D, S = D_all[idx], S_all[idx]
            try:
                M_try = PixelCalibrationService._solve_map(D, S)
            except ValueError:
                break
            r = PixelCalibrationService._per_move_residuals(D, S, M_try)
            med = float(np.median(r))
            spread = max(float(np.median(np.abs(r - med))) * 1.4826, 0.5)
            worst = int(np.argmax(r))
            # Outlier only if it stands well above the rest AND is more than a
            # pixel or so off (don't trim already sub-pixel-accurate fits).
            if not (r[worst] > med + 3.0 * spread and r[worst] > 1.5):
                break
            trial = idx[:worst] + idx[worst + 1 :]
            if np.linalg.matrix_rank(D_all[trial], tol=1e-9) < 2:
                break  # dropping it would make the rest collinear
            logger.info(
                "[pixel-cal] dropping outlier move (residual %.2f px, others ~%.2f)",
                float(r[worst]),
                med,
            )
            idx = trial

        # Absolute residual rejection (only when asked, e.g. the refined sweep).
        if reject_residual_px is not None:
            while len(idx) > 3:
                D, S = D_all[idx], S_all[idx]
                try:
                    M_try = PixelCalibrationService._solve_map(D, S)
                except ValueError:
                    break
                r = PixelCalibrationService._per_move_residuals(D, S, M_try)
                worst = int(np.argmax(r))
                if r[worst] <= float(reject_residual_px):
                    break
                trial = idx[:worst] + idx[worst + 1 :]
                if np.linalg.matrix_rank(D_all[trial], tol=1e-9) < 2:
                    break
                logger.info(
                    "[pixel-cal] rejecting move over %.1f px residual (%.2f px)",
                    float(reject_residual_px),
                    float(r[worst]),
                )
                idx = trial

        moves = [moves[i] for i in idx]
        D = np.array([[m.dx_mm, m.dy_mm] for m in moves], dtype=np.float64)
        S = np.array([[m.shift_x_px, m.shift_y_px] for m in moves], dtype=np.float64)

        # Weight each move by |shift| x quality so long, confident moves dominate.
        shift_mag = np.hypot(S[:, 0], S[:, 1])
        qual = np.array([max(m.quality, 1e-3) for m in moves], dtype=np.float64)
        weights = qual * np.clip(shift_mag, 1e-6, None)

        M = PixelCalibrationService._solve_map(D, S, weights=weights)
        P = np.linalg.inv(M)  # mm/px

        # Pixel sizes = length of each image-axis basis vector in stage space.
        px_x_um = float(np.linalg.norm(P[:, 0]) * 1000.0)
        px_y_um = float(np.linalg.norm(P[:, 1]) * 1000.0)

        # Rotation: where a +X stage move lands in image space.
        rotation_deg = float(np.degrees(np.arctan2(M[1, 0], M[0, 0])))

        # Shear: deviation from orthogonality of the mapped stage axes.
        c0, c1 = M[:, 0], M[:, 1]
        cross = c0[0] * c1[1] - c0[1] * c1[0]
        dot = c0[0] * c1[0] + c0[1] * c1[1]
        angle_between = float(np.degrees(np.arctan2(cross, dot)))
        shear_deg = abs(angle_between) - 90.0

        # RMS residual (pixels) of predicted vs measured shifts.
        pred = D @ M.T
        residual_px = float(np.sqrt(np.mean(np.sum((pred - S) ** 2, axis=1))))

        return PixelCalibration(
            stage_to_pixel=M,
            pixel_to_stage=P,
            pixel_size_x_um=px_x_um,
            pixel_size_y_um=px_y_um,
            rotation_deg=rotation_deg,
            shear_deg=shear_deg,
            residual_px=residual_px,
            n_points=len(moves),
            image_width=int(image_width),
            image_height=int(image_height),
            timestamp=timestamp or datetime.now().isoformat(),
            moves=list(moves),
            magnification_at_capture=magnification,
            min_quality=float(min(m.quality for m in moves)),
        )

    # ================================================================
    # Automated sweep (hardware-driven; callables for testability)
    # ================================================================

    def run_sweep(
        self,
        *,
        move_relative: Callable[[str, float], None],
        get_position: Callable[[str], float],
        grab_frame: Callable[[], np.ndarray],
        initial_pixel_um: Optional[float] = None,
        nominal_move_um: Optional[float] = None,
        target_shift_frac: float = 0.15,
        refine_shift_frac: float = 0.40,
        fractions: Optional[Sequence[float]] = None,
        quality_threshold: float = 0.3,
        crop: int = _DEFAULT_CROP,
        frames_to_average: int = 3,
        refine: bool = True,
        reject_residual_px: float = 2.0,
        max_move_um: Optional[float] = None,
        settle: Optional[Callable[[], None]] = None,
        magnification: Optional[float] = None,
        progress: Optional[Callable[[str, float], None]] = None,
        get_limits: Optional[Callable[[str], Optional[Tuple[float, float]]]] = None,
        limit_margin_mm: float = 0.05,
    ) -> PixelCalibration:
        """Drive an automated, two-stage calibration sweep and fit the result.

        Modeled on MicroManager's ``AutomaticCalibrationThread``: a **rough
        pass** of small, symmetric, directly-correlated moves gives a first
        stage->pixel map, then a **refined pass** drives the image content far
        out toward the frame edges and measures each shift by *feature tracking*
        (predict the displacement from the rough map, correlate only a small box
        around the predicted location — see :meth:`measure_shift_tracked`). The
        long lever arm of the refined moves is what makes the pixel size precise,
        and tracking keeps every correlation in the accurate sub-pixel regime.
        The final fit is weighted toward the long, clean moves and rejects any
        residual outliers (:meth:`fit_calibration`).

        Args:
            move_relative: ``(axis, delta_mm) -> None`` — jog one stage axis.
            get_position: ``(axis) -> float`` — read back an axis position (mm).
            grab_frame: ``() -> ndarray`` — current live frame.
            initial_pixel_um: rough pixel-size guess used to size the rough-pass
                moves. One of this or ``nominal_move_um`` is required: with
                neither, ``ValueError`` is raised before the stage moves.
            nominal_move_um: explicit rough-pass move size; overrides the guess.
            target_shift_frac: rough-pass shift as a fraction of the frame (kept
                small so the direct correlation is reliable).
            refine_shift_frac: refined-pass shift as a fraction of *half* the
                frame — how far out the tracked moves push the content.
            fractions: deprecated/ignored (the old single-pass multiplier list).
            quality_threshold: drop moves whose correlation quality is below.
            frames_to_average: frames averaged per position to cut shot noise
                (only helps if ``grab_frame`` yields fresh frames; ``settle`` is
                invoked between sub-grabs when provided).
            refine: run the refined tracking pass (set False for rough-only).
            reject_residual_px: absolute per-move residual rejection threshold
                for the final fit (MicroManager uses ~5 px).
            max_move_um: hard ceiling (µm) on how far the sweep takes the stage
                from its start position (max excursion), guess-proof. Caps the
                rough move (so a stale, too-large initial pixel guess can't
                over-size it) and scales down any refined move that would exceed
                it — so the content never travels more than this from center. The
                sweep never crosses more than a fraction of one field of view
                anyway; this bounds the pathological case. ``None`` = no absolute
                cap (limits/frame bounds still apply).
            settle: optional callable invoked after each move (e.g. sleep).
            magnification: objective magnification at capture (for the record).
            progress: ``(message, fraction)`` UI callback.
            get_limits: optional ``(axis) -> (min_mm, max_mm)`` soft limits. When
                given, moves are planned in a direction with headroom and clamped
                so the sweep never commands an out-of-range move.
            limit_margin_mm: keep-out margin from each soft limit.
        """

        def _say(msg: str, frac: float) -> None:
            logger.info("[pixel-cal] %s", msg)
            if progress:
                progress(msg, frac)

        def _avg_frame() -> np.ndarray:
            """Average ``frames_to_average`` live grabs (shot-noise reduction)."""
            n = max(1, int(frames_to_average))
            acc = self._to_2d(grab_frame())
            for _ in range(n - 1):
                if settle:
                    settle()
                acc = acc + self._to_2d(grab_frame())
            return acc / n

        if nominal_move_um is None and not initial_pixel_um:
            raise ValueError(
                "No pixel size is known to size the first move. Untick 'Auto (size from current "
                "pixel estimate)' and set 'Move size'."
            )

        ref = _avg_frame()
        if ref.ndim < 2:
            raise RuntimeError("Live frame is not a 2-D image; cannot calibrate.")
        h, w = ref.shape[-2:]

        # Tracking patch: a power-of-2 square ~1/4 the frame (MM convention),
        # used as the cross-correlation reference for the tracked refined pass.
        side = self._pow2_le(min(h, w) // 4)
        side = int(max(32, min(side, min(h, w))))
        ref_patch = self._center_patch(ref, side)

        if nominal_move_um is None:
            nominal_move_um = target_shift_frac * min(h, w) * initial_pixel_um
        nominal_mm = nominal_move_um / 1000.0

        # Guess-proof safety ceiling: cap the rough move so a stale, too-large
        # initial pixel-size guess can't balloon it (the move scales with the
        # guess), and scale down any refined move that would exceed it.
        cap_mm = (max_move_um / 1000.0) if max_move_um else None
        if cap_mm is not None and nominal_mm > cap_mm:
            _say(
                f"Capping rough move {nominal_move_um:.0f} -> {max_move_um:.0f} µm "
                "(max-move limit)",
                0.02,
            )
            nominal_mm = cap_mm
            nominal_move_um = float(max_move_um)

        def _cap_move(offx: float, offy: float) -> Tuple[float, float]:
            """Scale an (offx, offy) mm move down to the max-move ceiling."""
            if cap_mm is None:
                return offx, offy
            mag = float(np.hypot(offx, offy))
            if mag > cap_mm and mag > 0:
                f = cap_mm / mag
                return offx * f, offy * f
            return offx, offy

        _say(f"Nominal move {nominal_move_um:.1f} µm (frame {w}x{h})", 0.02)

        ox = float(get_position("x"))
        oy = float(get_position("y"))

        # Plan within the stage soft limits. The stage often starts near a limit
        # (e.g. Y at 24.96 of a 5..25 range), so a fixed +offset sweep would
        # command an out-of-range move that the stage layer hard-rejects. Pick a
        # direction with headroom per axis and clamp each target; the fit uses
        # read-back deltas, so a flipped or shortened move is still valid data.
        margin = max(0.0, float(limit_margin_mm))

        def _limits(axis: str) -> Optional[Tuple[float, float]]:
            if get_limits is None:
                return None
            try:
                lim = get_limits(axis)
            except Exception:  # noqa: BLE001 - treat unreadable limits as unknown
                return None
            return (float(lim[0]), float(lim[1])) if lim else None

        def _clamp(origin: float, target: float, axis: str) -> float:
            lim = _limits(axis)
            if lim is None:
                return target
            lo, hi = lim
            return min(max(target, lo + margin), hi - margin)

        def _room(origin: float, sign: float, axis: str) -> float:
            """Headroom (mm, >= 0) from ``origin`` toward ``sign`` within limits."""
            lim = _limits(axis)
            if lim is None:
                return float("inf")
            lo, hi = lim
            return (hi - margin - origin) if sign > 0 else (origin - lo - margin)

        lx, ly = _limits("x"), _limits("y")
        room_x = max(lx[1] - margin - ox, ox - lx[0] - margin) if lx else float("inf")
        room_y = max(ly[1] - margin - oy, oy - ly[0] - margin) if ly else float("inf")
        if room_x < nominal_mm and room_y < nominal_mm:
            raise RuntimeError(
                "Not enough stage travel at the current position "
                f"(X={ox:.3f}, Y={oy:.3f} mm) to run the calibration sweep. "
                "Move the stage toward the center of its range and retry."
            )

        def _goto(offx: float, offy: float) -> Tuple[float, float, np.ndarray]:
            """Move to clamped origin+offset; return (actual_dx, actual_dy, frame)."""
            tgt_x = _clamp(ox, ox + offx, "x")
            tgt_y = _clamp(oy, oy + offy, "y")
            cur_x = float(get_position("x"))
            cur_y = float(get_position("y"))
            dx_cmd = tgt_x - cur_x
            dy_cmd = tgt_y - cur_y
            # Since X and Y move sequentially, going between two in-cap points can
            # transit a corner at up to sqrt(2)x the excursion. Retract the axis
            # heading back toward origin FIRST so the path never bulges past the
            # larger endpoint (keeps every transient within the max-move ceiling).
            retract_x = abs(tgt_x - ox) < abs(cur_x - ox)
            retract_y = abs(tgt_y - oy) < abs(cur_y - oy)
            x_first = not (retract_y and not retract_x)
            seq = (
                [("x", dx_cmd), ("y", dy_cmd)]
                if x_first
                else [("y", dy_cmd), ("x", dx_cmd)]
            )
            for ax, dcmd in seq:
                if abs(dcmd) > 1e-6:
                    move_relative(ax, dcmd)
            if settle:
                settle()
            frame = _avg_frame()
            return (
                float(get_position("x")) - ox,
                float(get_position("y")) - oy,
                frame,
            )

        moves: List[CalibrationMove] = []
        try:
            # --- Rough pass: small, symmetric, directly-correlated moves ------
            # +/-X and +/-Y at the nominal size (whichever signs have headroom).
            rough: List[CalibrationMove] = []
            rough_plan: List[Tuple[str, float]] = []
            for axis, room in (("x", room_x), ("y", room_y)):
                for sign in (1.0, -1.0):
                    if _room(ox if axis == "x" else oy, sign, axis) >= nominal_mm:
                        rough_plan.append((axis, sign))
            for i, (axis, sign) in enumerate(rough_plan):
                frac = 0.05 + 0.30 * (i / max(len(rough_plan), 1))
                _say(f"Rough {i + 1}/{len(rough_plan)} ({sign:+.0f}{axis})", frac)
                offx, offy = (
                    (sign * nominal_mm, 0.0)
                    if axis == "x"
                    else (0.0, sign * nominal_mm)
                )
                try:
                    adx, ady, frame = _goto(offx, offy)
                except Exception as exc:  # noqa: BLE001 - skip a rejected move
                    _say(f"  skipped (move rejected: {exc})", frac)
                    continue
                su, sv, q = self.measure_shift(ref, frame, crop=crop)
                if q < quality_threshold:
                    _say(f"  dropped (quality {q:.2f} < {quality_threshold})", frac)
                    continue
                rough.append(CalibrationMove(adx, ady, su, sv, q, axis=f"rough-{axis}"))

            try:
                M0 = (
                    self._solve_map(
                        np.array([[m.dx_mm, m.dy_mm] for m in rough], dtype=np.float64),
                        np.array(
                            [[m.shift_x_px, m.shift_y_px] for m in rough],
                            dtype=np.float64,
                        ),
                    )
                    if len(rough) >= 2
                    else None
                )
            except ValueError:
                M0 = None

            moves.extend(rough)

            # --- Refined pass: large, tracked moves toward the frame edges ----
            if refine and M0 is not None:
                P0 = np.linalg.inv(M0)  # mm/px
                au = refine_shift_frac * (w / 2.0)
                av = refine_shift_frac * (h / 2.0)
                # Pixel-space targets: 4 corners + 4 axis points (both signs).
                targets_px: List[Tuple[float, float]] = []
                for su_s in (1.0, -1.0):
                    for sv_s in (1.0, -1.0):
                        targets_px.append((su_s * au, sv_s * av))
                for s in (1.0, -1.0):
                    targets_px.append((s * au, 0.0))
                    targets_px.append((0.0, s * av))

                half = side // 2
                cy, cx = h // 2, w // 2
                fine: List[CalibrationMove] = []
                for j, tpx in enumerate(targets_px):
                    frac = 0.35 + 0.6 * (j / max(len(targets_px), 1))
                    # Stage delta that should produce this pixel displacement,
                    # bounded by the guess-proof max-move ceiling.
                    d = P0 @ np.array(tpx, dtype=np.float64)
                    dx_cap, dy_cap = _cap_move(float(d[0]), float(d[1]))
                    adx, ady, frame = _goto(dx_cap, dy_cap)
                    # Predict the *achieved* shift from the rough map + readback.
                    pred = M0 @ np.array([adx, ady], dtype=np.float64)
                    # Skip if clamping shrank the lever arm too much, or the
                    # tracking box would fall outside the frame.
                    if np.hypot(*pred) < 0.3 * np.hypot(*tpx):
                        continue
                    ou, ov = int(round(pred[0])), int(round(pred[1]))
                    if (
                        cx + ou - half < 0
                        or cy + ov - half < 0
                        or cx + ou + half > w
                        or cy + ov + half > h
                    ):
                        continue
                    res = self.measure_shift_tracked(ref_patch, frame, pred, side)
                    if res is None:
                        continue
                    su, sv, q = res
                    _say(
                        f"Refined {len(fine) + 1} (shift {su:+.0f},{sv:+.0f} px, "
                        f"q {q:.2f})",
                        frac,
                    )
                    if q < quality_threshold:
                        continue
                    fine.append(CalibrationMove(adx, ady, su, sv, q, axis="fine"))
                moves.extend(fine)
        finally:
            # Always try to return to the starting position (even on error/cancel).
            _say("Returning to origin", 0.97)
            try:
                rx = ox - float(get_position("x"))
                ry = oy - float(get_position("y"))
                if abs(rx) > 1e-6:
                    move_relative("x", rx)
                if abs(ry) > 1e-6:
                    move_relative("y", ry)
            except Exception as exc:  # noqa: BLE001 - best-effort restore
                logger.warning("[pixel-cal] could not return to origin: %s", exc)

        if len(moves) < 2:
            raise RuntimeError(
                f"Only {len(moves)} usable measurement(s) after quality "
                f"filtering — check focus, sample texture, and lighting."
            )

        try:
            cal = self.fit_calibration(
                moves,
                image_width=w,
                image_height=h,
                magnification=magnification,
                reject_residual_px=reject_residual_px,
            )
        except ValueError as exc:
            raise RuntimeError(
                f"Calibration fit failed ({exc}). The sweep needs moves along two "
                "independent directions — check that both X and Y produced usable "
                "shifts (focus, texture, lighting)."
            ) from exc

        self._calibration = cal
        _say(
            f"Done: {cal.pixel_size_x_um:.4f}/{cal.pixel_size_y_um:.4f} µm/px, "
            f"rot {cal.rotation_deg:.2f}°, residual {cal.residual_px:.2f}px "
            f"({cal.n_points} pts)",
            1.0,
        )
        return cal

    # ================================================================
    # Magnification / field-of-view report
    # ================================================================

    def magnification_report(
        self,
        calibration: Optional[PixelCalibration] = None,
        hardware_config=None,
    ) -> dict:
        """Derive the magnification and field of view implied by a calibration.

        The acquisition server (and its automatic tiling) sizes each tile from
        the **objective magnification** it is told. If that estimate is wrong,
        the computed field of view is wrong and adjacent tiles are spaced
        incorrectly — too-low a magnification overestimates the FOV and leaves
        gaps between tiles. This turns the measured sample-plane pixel size into
        the magnification numbers to enter server-side, plus the field of view
        (the convention-independent figure that actually drives tile spacing).

        Returns a dict with:

        * ``objective_magnification`` — value for the server's *Objective lens
          magnification* (folds out the tube-lens factor, matching this app's
          and ``config_loader``'s convention).
        * ``system_magnification`` — total magnification (= ``sensor /
          measured``); use this if the server treats its magnification field as
          ``sensor_pixel / mag`` directly (no separate tube-lens term).
        * ``fov_x_mm`` / ``fov_y_mm`` — field of view at the calibration's AOI.
        * ``full_sensor_fov_x_mm`` / ``..._y_mm`` — FOV across the full sensor
          (AOI-independent), for comparison with the server's tile pitch.
        * the sensor pixel size, tube ratio, AOI, and the previous objective
          magnification (for an old→new comparison).
        """
        cal = calibration or self._calibration
        if cal is None:
            raise ValueError("No calibration available for a magnification report")

        hw = hardware_config
        if hw is None:
            from py2flamingo.configs.config_loader import get_hardware_config

            hw = get_hardware_config()

        sensor = float(getattr(hw, "sensor_pixel_size_um", 6.5))
        tube = float(getattr(hw, "tube_lens_focal_length_mm", 200.0))
        ref = float(getattr(hw, "reference_tube_lens_mm", 200.0)) or 200.0
        tube_ratio = (tube / ref) if ref else 1.0
        sensor_w = int(getattr(hw, "sensor_width_px", 2048))
        sensor_h = int(getattr(hw, "sensor_height_px", 2048))

        measured = float(cal.mean_pixel_size_um)
        system_mag = sensor / measured if measured > 1e-9 else float("nan")
        objective_mag = system_mag / tube_ratio if tube_ratio else float("nan")

        width = int(cal.image_width) or sensor_w
        height = int(cal.image_height) or sensor_h

        return {
            "measured_pixel_um": measured,
            "pixel_size_x_um": float(cal.pixel_size_x_um),
            "pixel_size_y_um": float(cal.pixel_size_y_um),
            "sensor_pixel_um": sensor,
            "tube_ratio": tube_ratio,
            "system_magnification": system_mag,
            "objective_magnification": objective_mag,
            "previous_objective_magnification": float(
                getattr(hw, "objective_magnification", 0.0)
            ),
            "aoi_px": (width, height),
            "fov_x_mm": width * float(cal.pixel_size_x_um) / 1000.0,
            "fov_y_mm": height * float(cal.pixel_size_y_um) / 1000.0,
            "full_sensor_fov_x_mm": sensor_w * measured / 1000.0,
            "full_sensor_fov_y_mm": sensor_h * measured / 1000.0,
        }

    # ================================================================
    # Persistence
    # ================================================================

    @property
    def calibration(self) -> Optional[PixelCalibration]:
        return self._calibration

    def save(self, calibration: Optional[PixelCalibration] = None) -> None:
        cal = calibration or self._calibration
        if cal is None:
            raise ValueError("No calibration to save")
        # Stamp the current optics signature so config_loader can tell whether
        # this calibration still applies after an objective/tube change.
        if not cal.optics_signature:
            try:
                from py2flamingo.configs.config_loader import get_hardware_config

                cal.optics_signature = get_hardware_config().optics_signature
            except Exception:
                logger.debug("Could not stamp optics signature", exc_info=True)
        self._calibration = cal
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "calibration": cal.to_dict()}
            with open(self._file, "w") as f:
                json.dump(payload, f, indent=2)
            logger.info("Saved pixel calibration to %s", self._file)
            # config_loader reads pixel_calibration.json as the top-priority
            # pixel-size source; drop its cache so the new value takes effect
            # without needing a reconnect.
            try:
                from py2flamingo.configs.config_loader import invalidate_hardware_config

                invalidate_hardware_config()
            except Exception:
                logger.debug("Could not invalidate hardware config", exc_info=True)
        except Exception as e:
            logger.error("Error saving pixel calibration: %s", e, exc_info=True)
            raise

    def load(self) -> Optional[PixelCalibration]:
        # Reads from _read_file, which may be the shared pre-split file; saves
        # always go to _file, this scope's own. Whether a calibration read this
        # way actually applies is decided by its optics_signature, not by where
        # it was found (see config_loader._apply_optics_overlays).
        try:
            if not self._read_file.exists():
                return None
            with open(self._read_file, "r") as f:
                data = json.load(f)
            cal_data = data.get("calibration")
            if cal_data:
                self._calibration = PixelCalibration.from_dict(cal_data)
                logger.info("Loaded pixel calibration from %s", self._read_file)
            return self._calibration
        except Exception as e:
            logger.error("Error loading pixel calibration: %s", e, exc_info=True)
            self._calibration = None
            return None

    # ================================================================
    # Config patching (preview / confirm; comment-preserving)
    # ================================================================

    @staticmethod
    def _configs_dir() -> Path:
        return Path(__file__).resolve().parent.parent / "configs"

    @staticmethod
    def _read_yaml_value(text: str, key: str) -> Optional[float]:
        m = re.search(rf"^\s*{re.escape(key)}\s*:\s*([\d.eE+-]+)", text, re.MULTILINE)
        return float(m.group(1)) if m else None

    def propose_config_patch(
        self,
        calibration: Optional[PixelCalibration] = None,
        configs_dir: Optional[Path] = None,
    ) -> List[dict]:
        """Return the proposed old->new edits (no files touched).

        Each entry: ``{file, key, old, new, note}``. ``stitching_config.yaml``'s
        ``pixel_size_um`` is set to the measured mean pixel size directly;
        ``microscope_hardware.yaml``'s ``objective_magnification`` is set so the
        file's own ``effective_pixel_size_um`` (which folds in the tube-lens
        factor) equals the measurement.
        """
        cal = calibration or self._calibration
        if cal is None:
            raise ValueError("No calibration available to propose a patch")
        cdir = Path(configs_dir) if configs_dir else self._configs_dir()
        measured = round(cal.mean_pixel_size_um, 4)
        patches: List[dict] = []

        # --- stitching_config.yaml: pixel_size_um <- measured (direct) ---
        sc = cdir / "stitching_config.yaml"
        if sc.exists():
            old = self._read_yaml_value(sc.read_text(), "pixel_size_um")
            patches.append(
                {
                    "file": str(sc),
                    "key": "pixel_size_um",
                    "old": old,
                    "new": measured,
                    "note": "Image-plane pixel size measured by the calibrator.",
                }
            )

        # --- microscope_hardware.yaml: objective_magnification (back-computed) ---
        hw = cdir / "microscope_hardware.yaml"
        if hw.exists():
            txt = hw.read_text()
            sensor = self._read_yaml_value(txt, "sensor_pixel_size_um") or 6.5
            tube = self._read_yaml_value(txt, "tube_lens_focal_length_mm") or 200.0
            ref = self._read_yaml_value(txt, "reference_tube_lens_mm") or 200.0
            old_mag = self._read_yaml_value(txt, "objective_magnification")
            # effective_pixel = sensor / (obj_mag * tube/ref) == measured
            # -> obj_mag = sensor / (measured * tube/ref)
            new_mag = round(sensor / (measured * (tube / ref)), 4)
            patches.append(
                {
                    "file": str(hw),
                    "key": "objective_magnification",
                    "old": old_mag,
                    "new": new_mag,
                    "note": (
                        f"Set so derived effective_pixel_size_um = {measured} µm "
                        f"(sensor {sensor} µm, tube/ref {tube}/{ref}). This is the "
                        f"'Objective lens magnification' to enter on the acquisition "
                        f"server so its automatic tiling spaces tiles correctly."
                    ),
                }
            )
        return patches

    @staticmethod
    def update_scope_settings_magnification(
        scope_settings_path: Path, new_mag: float
    ) -> bytes:
        """Set ``Objective lens magnification`` in a ScopeSettings.txt to
        ``new_mag``, preserving everything else, and return the new file bytes
        (ready to push to the scope via SCOPE_SETTINGS_SAVE).

        This is what makes a fresh calibration actually reach the acquisition
        server: the C++ scope stamps its ``Objective lens magnification`` into
        every acquisition's ScopeSettings.txt, so downstream tools (e.g. the
        standalone stitcher) read the calibrated value instead of a stale mag.

        Raises FileNotFoundError if the file is missing, ValueError if the
        magnification field is absent.
        """
        path = Path(scope_settings_path)
        text = path.read_text(encoding="utf-8", errors="replace")
        # Replace only the number; keep the key, spacing, and the rest of the
        # file byte-for-byte so the C++ parser sees the same structure.
        new_text, n = re.subn(
            r"(Objective lens magnification\s*=\s*)[\d.]+",
            lambda m: f"{m.group(1)}{new_mag}",
            text,
        )
        if n == 0:
            raise ValueError(
                "No 'Objective lens magnification' field found in ScopeSettings.txt"
            )
        path.write_text(new_text, encoding="utf-8")
        return new_text.encode("utf-8")

    @staticmethod
    def apply_config_patch(patches: Sequence[dict]) -> List[str]:
        """Apply patches with a one-time ``.bak`` per file; preserves comments.

        Returns the list of files written.
        """
        written: List[str] = []
        by_file: dict = {}
        for p in patches:
            by_file.setdefault(p["file"], []).append(p)

        for fpath, edits in by_file.items():
            path = Path(fpath)
            text = path.read_text()
            bak = path.with_suffix(path.suffix + ".bak")
            if not bak.exists():
                shutil.copy2(path, bak)
            for e in edits:
                key = e["key"]
                new = e["new"]
                pattern = rf"^(\s*{re.escape(key)}\s*:\s*)([\d.eE+-]+)(.*)$"
                repl = rf"\g<1>{new}\g<3>"
                text, count = re.subn(pattern, repl, text, count=1, flags=re.MULTILINE)
                if count == 0:
                    raise ValueError(f"Key '{key}' not found in {fpath}")
            path.write_text(text)
            written.append(fpath)
            logger.info("Patched %s (backup at %s.bak)", fpath, fpath)
        return written


def get_calibrated_pixel_size_um(
    calibration_file: Optional[str] = None,
) -> Optional[float]:
    """Return the measured mean XY pixel size (µm/px), or None if uncalibrated.

    Lightweight reader for consumers (stitching, visualization) that want to
    prefer the empirical calibration over the static YAML default.
    """
    try:
        svc = PixelCalibrationService(calibration_file=calibration_file)
        cal = svc.calibration
        return cal.mean_pixel_size_um if cal else None
    except Exception:
        return None
