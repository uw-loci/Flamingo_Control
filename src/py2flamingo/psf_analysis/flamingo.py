"""Bead stacks from a Flamingo acquisition folder, with their voxel size.

Tile discovery, file reading and the pixel-size basis come from the
``flamingo_stitcher`` package (installed with py2flamingo), so PSF Analysis
reads an acquisition exactly as the stitcher does: both folder layouts, raw or
TIFF tiles, and both metadata formats (``ScopeSettings.txt`` on older servers,
``SystemMetaData.txt`` from the 2026-10-06 build on). Every voxel-size value
carries the file it came from.

Only functions present in flamingo-stitcher 0.14.1 are used.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

SIDE_NAMES = {0: "left (I0)", 1: "right (I1)"}

# A requested Z step and a measured one that differ by more than this
# fraction are reported.
_Z_STEP_AGREEMENT = 0.02
# Workflow.txt writes start and end Z in mm to 3 decimals: each end may be
# off by up to 0.5 um.
_WORKFLOW_Z_ROUNDING_UM = 0.5


@dataclass
class FlamingoStack:
    """One (tile, channel, illumination side) Z stack of an acquisition.

    Attributes:
        label: short name for tables, e.g. ``"X001 Y000, 561 nm, left (I0)"``.
        path: the raw or TIFF file.
        channel / side: hardware channel index and illumination side (0 left).
        wavelength_nm: excitation wavelength, or None if unknown.
        voxel_um: (z, y, x) in micrometers; an entry is None if unknown.
        sources: where each value came from, keyed ``"xy"`` and ``"z"``.
        position_mm: stage (x, y) of the tile.
        warnings: things the user should know before trusting the numbers.
    """

    label: str
    path: Path
    channel: int
    side: int
    wavelength_nm: Optional[float]
    voxel_um: Tuple[Optional[float], Optional[float], Optional[float]]
    sources: Dict[str, str]
    position_mm: Tuple[float, float]
    warnings: List[str] = field(default_factory=list)
    _tile: Any = field(default=None, repr=False)

    def load(self) -> np.ndarray:
        """The (Z, Y, X) stack; raw files are memory-mapped, not read whole."""
        from flamingo_stitcher.pipeline import load_tile_volume

        t = self._tile
        return load_tile_volume(self.path, t.n_planes, t.frame_width, t.frame_height)


def _workflow_plane_spacing_um(
    acq_dir: Path, tile_folder: Path
) -> Tuple[Optional[float], Optional[Path]]:
    """``Plane spacing (um)`` from the nearest Workflow.txt, with its path."""
    for wf in (
        acq_dir / "Workflow.txt",
        tile_folder / "Workflow.txt",
        tile_folder.parent / "Workflow.txt",
    ):
        try:
            text = wf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(r"Plane spacing \(um\)\s*=\s*([\d.]+)", text)
        if m:
            value = float(m.group(1))
            return (value if value > 0 else None), wf
    return None, None


def _stage_z_um(raw_path: Path) -> Tuple[Optional[np.ndarray], Optional[Path]]:
    """Per-plane stage Z (um) from the stack's ImageTiming.txt, if present.

    The server writes one line per plane with the stage positions read during
    the stack (``3=<z in mm>``).
    """
    timing = raw_path.with_name(raw_path.stem + "_ImageTiming.txt")
    try:
        text = timing.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    z = [
        float(m.group(1)) * 1000.0
        for m in re.finditer(r"(?m)^\s*\d+\s.*?\b3=([-\d.]+)", text)
    ]
    return (np.asarray(z), timing) if len(z) >= 3 else (None, None)


def _measured_step(z_um: np.ndarray) -> Tuple[float, int]:
    """(mean step while moving, planes after the stage stopped)."""
    steps = np.diff(z_um)
    moving = np.median(np.abs(steps))
    still = 0
    for st in steps[::-1]:
        if abs(st) < 0.1 * moving:
            still += 1
        else:
            break
    last = len(z_um) - 1 - still
    return float((z_um[last] - z_um[0]) / last) if last > 0 else 0.0, still


def _discover(acq_dir: Path):
    from flamingo_stitcher.pipeline import discover_flat_tiles, discover_tiles

    for finder in (discover_flat_tiles, discover_tiles):
        try:
            tiles = finder(acq_dir)
        except Exception as e:  # noqa: BLE001 - try the other layout
            logger.debug("%s failed on %s: %s", finder.__name__, acq_dir, e)
            continue
        if tiles:
            return tiles
    return []


def list_stacks(acq_dir) -> Tuple[List[FlamingoStack], Dict[str, Any]]:
    """Every Z stack in an acquisition, with voxel size and its sources.

    Returns:
        ``(stacks, info)``; ``info`` has ``"microscope"`` (name or None) and
        ``"pixel_basis"`` (a sentence naming the objective, binning and sensor
        values and their files).

    Raises:
        ValueError: the folder holds no Flamingo tile stacks.
    """
    from flamingo_stitcher.pipeline import (
        channel_wavelength_nm,
        describe_pixel_basis,
        pixel_size_basis,
    )

    acq = Path(acq_dir)
    tiles = _discover(acq)
    if not tiles:
        raise ValueError(f"No Flamingo tile stacks found in {acq}")

    info: Dict[str, Any] = {"microscope": None, "pixel_basis": None}
    try:
        from flamingo_stitcher.orientation import read_microscope_name

        info["microscope"] = read_microscope_name(acq)
    except Exception as e:  # noqa: BLE001
        logger.debug("No microscope name: %s", e)

    xy_um: Optional[float] = None
    xy_source = "not recorded in the acquisition"
    common_warnings: List[str] = []
    try:
        basis = pixel_size_basis(acq)
        info["pixel_basis"] = describe_pixel_basis(basis)
        xy_um = basis.get("pixel_um")
        if xy_um:
            xy_source = info["pixel_basis"]
        elif basis.get("magnification") and basis["binning"][0] != basis["binning"][1]:
            common_warnings.append(
                f"The camera binned X and Y differently ({basis['binning'][0]}x"
                f"{basis['binning'][1]}); enter the pixel size by hand."
            )
    except Exception as e:  # noqa: BLE001 - the user can still type it
        logger.warning("Could not work out the pixel size for %s: %s", acq, e)

    stacks: List[FlamingoStack] = []
    for tile in tiles:
        wf_z, wf_path = _workflow_plane_spacing_um(acq, Path(tile.folder))
        tile_warnings = list(common_warnings)
        if getattr(tile, "metadata_warning", None):
            tile_warnings.append(tile.metadata_warning)

        if getattr(tile, "tile_index", None):
            where = f"X{tile.tile_index[0]:03d} Y{tile.tile_index[1]:03d}"
        else:
            where = f"X {tile.x_mm:.3f} Y {tile.y_mm:.3f} mm"
        for ch in sorted(tile.raw_files):
            wl = channel_wavelength_nm(ch)
            for side in sorted(tile.raw_files[ch]):
                raw = Path(tile.raw_files[ch][side])
                z_um, z_source, warnings = _z_step(tile, raw, wf_z, wf_path)
                warnings = tile_warnings + warnings
                parts = [where, f"{wl:g} nm" if wl else f"channel {ch}"]
                if len(tile.raw_files[ch]) > 1 or side:
                    parts.append(SIDE_NAMES.get(side, f"side {side}"))
                stacks.append(
                    FlamingoStack(
                        label=", ".join(parts),
                        path=raw,
                        channel=int(ch),
                        side=int(side),
                        wavelength_nm=wl,
                        voxel_um=(z_um, xy_um, xy_um),
                        sources={"xy": xy_source, "z": z_source},
                        position_mm=(float(tile.x_mm), float(tile.y_mm)),
                        warnings=warnings,
                        _tile=tile,
                    )
                )
    return stacks, info


def _z_step(tile, raw: Path, wf_z, wf_path) -> Tuple[Optional[float], str, List[str]]:
    """(Z step um, its source, warnings) for one stack.

    The stage positions the server recorded for each plane are a measurement
    and win; the requested spacing in Workflow.txt is the fallback, checked
    against the stack's start, end and plane count allowing for the 0.001 mm
    rounding of those positions.
    """
    warnings: List[str] = []
    z_pos, timing = _stage_z_um(raw)
    if z_pos is not None:
        step, still = _measured_step(z_pos)
        if still:
            warnings.append(
                f"The stage stopped {still} planes before the end of the stack "
                f"(its recorded positions stop changing), so those planes repeat "
                f"one position."
            )
        if step > 0:
            if wf_z and abs(step - wf_z) > _Z_STEP_AGREEMENT * wf_z:
                warnings.append(
                    f"Requested Z step {wf_z:g} um, but the stage moved {step:.4g} um "
                    f"per plane ({timing.name}); the measured step is used."
                )
            return step, f"stage positions in {timing.name}", warnings
    n = tile.n_planes
    data_z = tile.z_step_mm * 1000.0 if n > 1 else None
    if wf_z:
        tolerance = _Z_STEP_AGREEMENT * wf_z + 2 * _WORKFLOW_Z_ROUNDING_UM / max(
            1, n - 1
        )
        if data_z and abs(data_z - wf_z) > tolerance:
            warnings.append(
                f"Z step {wf_z:g} um in {wf_path.name}, but the stack's start, "
                f"end and plane count give {data_z:.4g} um."
            )
        return wf_z, f"Plane spacing in {wf_path.name}", warnings
    if data_z:
        return data_z, "stack start, end and plane count", warnings
    return None, "not recorded in the acquisition", warnings


def repeated_end_planes(volume: np.ndarray, *, min_run: int = 3) -> int:
    """How many planes at the end of a stack show no movement between them.

    If the stage reaches the end of its travel before the camera has taken all
    the planes, it stops there and the remaining planes all image the same
    position. Those planes differ only by camera noise, so the recorded Z step
    is then larger than the real one.

    The test: for each pair of neighboring planes, the squared change of the
    bright (bead) pixels relative to their brightness. For shot noise alone
    this ratio is about the camera's gain; a bead moving through the sheet
    adds to it. A run of at least ``min_run`` pairs at the end of the stack
    well below the typical value of the first half is reported. Without bright
    pixels in both halves the answer is 0 (no evidence either way).

    Args:
        volume: (Z, Y, X) stack.
        min_run: shortest run of still pairs that is reported.

    Returns:
        The number of planes after the last one with movement (0 if none).
    """
    n = volume.shape[0]
    if n < 2 * min_run + 4:
        return 0
    step = max(1, int(np.sqrt(volume.shape[1] * volume.shape[2] / 250_000)))
    sample = np.asarray(volume[:, ::step, ::step], dtype=np.float32)
    bg = float(np.median(sample))
    mad = float(np.median(np.abs(sample - bg))) or 1.0
    bright = bg + 8.0 * 1.4826 * mad
    ratio = np.full(n, np.nan)
    for i in range(1, n):
        a, b = sample[i - 1], sample[i]
        m = (a > bright) | (b > bright)
        if m.sum() < 20:
            continue
        signal = float(np.mean(a[m] + b[m] - 2.0 * bg))
        if signal <= 0:
            continue
        ratio[i] = float(np.mean((b[m] - a[m]) ** 2)) / signal
    first_half = ratio[1 : n // 2]
    first_half = first_half[np.isfinite(first_half)]
    if first_half.size < 3:
        return 0
    typical = float(np.median(first_half))
    run = 0
    for i in range(n - 1, 0, -1):
        if np.isfinite(ratio[i]) and ratio[i] < 0.3 * typical:
            run += 1
        else:
            break
    return run if run >= min_run else 0
