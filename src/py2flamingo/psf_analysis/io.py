"""File loading for PSF analysis: TIFF / npy / Zarr to (volume, voxel size).

Self-contained (no other py2flamingo imports) so the ``psf_analysis`` package can
be extracted to its own repository. Flamingo acquisition folders are read by
:mod:`py2flamingo.psf_analysis.flamingo`.

A bead stack is a grayscale (Z, Y, X) volume. Files that do not say which axis
is Z (plain multi-page TIFFs, ImageJ stacks saved without slice information)
are read with their page axis as Z. Color (RGB) images are refused: they are
screenshots or exports, never what the camera recorded. Voxel sizes are
converted to micrometers from the unit the file states; a size in pixels or an
unknown unit is reported as missing rather than guessed.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

VoxelSize = Tuple[Optional[float], Optional[float], Optional[float]]  # (z, y, x) um

# Micrometers per unit, for the unit spellings OME, ImageJ and OME-Zarr use.
_UM_PER_UNIT = {
    "pm": 1e-6,
    "picometer": 1e-6,
    "a": 1e-4,
    "å": 1e-4,
    "angstrom": 1e-4,
    "nm": 1e-3,
    "nanometer": 1e-3,
    "um": 1.0,
    "µm": 1.0,
    "μm": 1.0,
    "\\u00b5m": 1.0,
    "micron": 1.0,
    "microns": 1.0,
    "micrometer": 1.0,
    "mm": 1e3,
    "millimeter": 1e3,
    "cm": 1e4,
    "centimeter": 1e4,
    "m": 1e6,
    "meter": 1e6,
}

_COLOR_MSG = (
    "{what} is a color (RGB) image. PSF analysis needs the grayscale bead stack "
    "as the camera recorded it, not a screenshot or color export."
)


def to_micrometers(value, unit: Optional[str]) -> Optional[float]:
    """``value`` in ``unit`` as micrometers; None if the unit is not a length.

    Args:
        value: the size as stored in the file.
        unit: its unit; None or empty means micrometers (the OME default).
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(v) or v <= 0:
        return None
    key = (unit or "um").strip().lower()
    factor = _UM_PER_UNIT.get(key)
    if factor is None:
        logger.warning("Voxel size unit %r is not a length; ignoring it", unit)
        return None
    return v * factor


def load_volume(
    path,
    *,
    channel: Optional[int] = None,
) -> Tuple[np.ndarray, VoxelSize]:
    """Load one 3-D grayscale channel and its voxel size from a file.

    Args:
        path: ``.npy``, ``.tif``/``.tiff``/``.ome.tif(f)``, or a ``.zarr`` directory.
        channel: for multi-channel files, which channel (default: the first).

    Returns:
        ``(volume, (z_um, y_um, x_um))``. A voxel size the file does not state
        in a length unit is None.

    Raises:
        FileNotFoundError: path missing.
        ValueError: unsupported type, color image, or channel absent.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Input not found: {p}")

    suffix = p.suffix.lower()
    name = p.name.lower()
    if suffix == ".npy":
        volumes, voxel = _load_npy(p)
    elif suffix in (".tif", ".tiff") or name.endswith((".ome.tif", ".ome.tiff")):
        volumes, voxel = _load_tiff(p)
    elif suffix == ".zarr" or name.endswith(".ome.zarr"):
        volumes, voxel = _load_zarr(p)
    else:
        raise ValueError(
            f"Unsupported input type {suffix!r} for {p}. "
            "Supported: .npy, .tif/.tiff/.ome.tif, .zarr/.ome.zarr, or a "
            "Flamingo acquisition folder"
        )

    vol = _select_channel(volumes, channel)
    return vol, voxel


# ---------------------------------------------------------------------------
# Format loaders
# ---------------------------------------------------------------------------


def _load_npy(p: Path) -> Tuple[Dict[int, np.ndarray], VoxelSize]:
    arr = np.load(str(p), mmap_mode="r")
    logger.info("Loaded .npy %s: shape=%s dtype=%s", p.name, arr.shape, arr.dtype)
    if arr.ndim == 3 and arr.shape[-1] in (3, 4) and min(arr.shape[:2]) > 4:
        raise ValueError(_COLOR_MSG.format(what=p.name))
    return _split_array(arr, axes=None), (None, None, None)


def _load_tiff(p: Path) -> Tuple[Dict[int, np.ndarray], VoxelSize]:
    import tifffile

    with tifffile.TiffFile(str(p)) as tif:
        series = tif.series[0]
        axes = series.axes
        if "S" in axes and series.shape[axes.index("S")] in (3, 4):
            raise ValueError(_COLOR_MSG.format(what=p.name))
        arr = series.asarray()
        voxel = _voxel_from_tiff(tif)
    logger.info(
        "Loaded TIFF %s: shape=%s dtype=%s axes=%s voxel=%s",
        p.name,
        arr.shape,
        arr.dtype,
        axes,
        voxel,
    )
    return _split_array(arr, axes=axes), voxel


def _ome_pixels_attr(ome: str, name: str) -> Optional[str]:
    m = re.search(rf'\b{name}="([^"]*)"', ome)
    return m.group(1) if m else None


def _voxel_from_tiff(tif) -> VoxelSize:
    """(z, y, x) voxel size in um from OME-XML, else ImageJ metadata."""
    ome = getattr(tif, "ome_metadata", None)
    if ome:
        sizes = []
        for axis in ("Z", "Y", "X"):
            value = _ome_pixels_attr(ome, f"PhysicalSize{axis}")
            unit = _ome_pixels_attr(ome, f"PhysicalSize{axis}Unit")
            sizes.append(to_micrometers(value, unit) if value is not None else None)
        if any(s is not None for s in sizes):
            return tuple(sizes)  # type: ignore[return-value]

    ij = getattr(tif, "imagej_metadata", None)
    if ij:
        unit = ij.get("unit")
        if unit is None or str(unit).strip().lower() in ("pixel", "pixels", ""):
            return (None, None, None)
        z = to_micrometers(ij.get("spacing"), unit) if ij.get("spacing") else None
        page = tif.pages[0]
        xy = []
        for tag in ("YResolution", "XResolution"):
            t = page.tags.get(tag)
            per_unit = None
            if t is not None:
                num, den = t.value if isinstance(t.value, tuple) else (t.value, 1)
                per_unit = float(num) / float(den) if den else None
            xy.append(to_micrometers(1.0 / per_unit, unit) if per_unit else None)
        return (z, xy[0], xy[1])
    return (None, None, None)


def _load_zarr(p: Path) -> Tuple[Dict[int, np.ndarray], VoxelSize]:
    """OME-Zarr / plain Zarr: the finest resolution level and its voxel size."""
    import zarr

    root = zarr.open(str(p), mode="r")
    node, scale, axes_meta = _find_ngff_array(root)
    arr = np.asarray(node[:])
    if axes_meta and len(axes_meta) == arr.ndim:
        axes = "".join(_ngff_axis_letter(a) for a in axes_meta)
    else:
        axes = "CZYX" if arr.ndim == 4 else ("ZYX" if arr.ndim == 3 else None)
    logger.info(
        "Loaded zarr %s: shape=%s dtype=%s axes=%s scale=%s",
        p.name,
        arr.shape,
        arr.dtype,
        axes,
        scale,
    )

    voxel: VoxelSize = (None, None, None)
    if scale is not None and axes and len(scale) == len(axes):
        units = [
            a.get("unit") if isinstance(a, dict) else None for a in (axes_meta or [])
        ]
        out = []
        for letter in ("Z", "Y", "X"):
            if letter in axes:
                i = axes.index(letter)
                out.append(
                    to_micrometers(scale[i], units[i] if i < len(units) else None)
                )
            else:
                out.append(None)
        voxel = tuple(out)  # type: ignore[assignment]
    return _split_array(arr, axes=axes), voxel


def _ngff_axis_letter(axis) -> str:
    name = (axis.get("name") if isinstance(axis, dict) else str(axis)) or "?"
    return {"t": "T", "c": "C", "z": "Z", "y": "Y", "x": "X"}.get(name.lower(), "Q")


def _find_ngff_array(root):
    """(array node, scale list or None, NGFF axes list or None), finest level."""
    import zarr

    if isinstance(root, zarr.Array):
        return root, None, None
    attrs = dict(root.attrs)
    multiscales = attrs.get("multiscales") or attrs.get("ome", {}).get("multiscales")
    if multiscales:
        ms = multiscales[0]
        ds = ms.get("datasets", [])
        if ds:
            scale = None
            for t in ds[0].get("coordinateTransformations", []):
                if t.get("type") == "scale":
                    scale = list(t.get("scale"))
            # A multiscale-level scale multiplies the dataset's own.
            for t in ms.get("coordinateTransformations", []):
                if t.get("type") == "scale" and scale is not None:
                    scale = [a * b for a, b in zip(scale, t.get("scale"))]
            return root[ds[0]["path"]], scale, ms.get("axes")
    for _key, val in root.arrays():
        return val, None, None
    for _key, grp in root.groups():
        return _find_ngff_array(grp)
    raise ValueError("No array found in zarr store")


# ---------------------------------------------------------------------------
# Axis handling
# ---------------------------------------------------------------------------

_SPATIAL = ("Z", "Y", "X")
# Axes that mean "a sequence of planes" when a file does not label Z.
_PLANE_SEQUENCE = ("I", "Q")


def _split_array(arr: np.ndarray, *, axes: Optional[str]) -> Dict[int, np.ndarray]:
    if axes:
        return _split_with_axes(arr, axes)
    return _split_by_ndim(arr)


def _split_with_axes(arr: np.ndarray, axes: str) -> Dict[int, np.ndarray]:
    axes = axes.upper()
    if len(axes) != arr.ndim:
        return _split_by_ndim(arr)
    if "Z" not in axes:
        seq = next((a for a in _PLANE_SEQUENCE if a in axes), None)
        if seq is None and "C" in axes and arr.shape[axes.index("C")] > 4:
            # ImageJ reports an unlabeled stack as channels; more than four
            # "channels" in a bead file is a Z stack.
            seq = "C"
        if seq is not None:
            axes = axes.replace(seq, "Z", 1)
    while True:
        reducible = [i for i, a in enumerate(axes) if a not in _SPATIAL + ("C",)]
        if not reducible:
            break
        i = reducible[0]
        if arr.shape[i] > 1:
            logger.warning(
                "Using only the first of %d entries along axis %r",
                arr.shape[i],
                axes[i],
            )
        arr = np.take(arr, 0, axis=i)
        axes = axes[:i] + axes[i + 1 :]
    if "C" in axes:
        ci = axes.index("C")
        arr = np.moveaxis(arr, ci, 0)
        axes = axes[:ci] + axes[ci + 1 :]
        return {c: _to_3d(arr[c], axes) for c in range(arr.shape[0])}
    return {0: _to_3d(arr, axes)}


def _split_by_ndim(arr: np.ndarray) -> Dict[int, np.ndarray]:
    if arr.ndim <= 3:
        return {0: _to_3d(arr)}
    if arr.ndim == 4:
        return {c: _to_3d(arr[c]) for c in range(arr.shape[0])}
    return _split_by_ndim(arr[0])


def _to_3d(arr: np.ndarray, axes: Optional[str] = None) -> np.ndarray:
    """A (Z, Y, X) view: spatial axes in that order, a missing Z added as 1."""
    if axes is not None and set(axes) <= set(_SPATIAL) and len(axes) == arr.ndim:
        order = [axes.index(a) for a in _SPATIAL if a in axes]
        arr = np.transpose(arr, order)
        if "Z" not in axes:
            arr = arr[np.newaxis, ...]
        if arr.ndim == 3:
            return arr
    if arr.ndim == 2:
        return arr[np.newaxis, ...]
    if arr.ndim == 3:
        return arr
    if arr.ndim < 2:
        raise ValueError(f"Image has too few dimensions: shape={arr.shape}")
    while arr.ndim > 3:
        arr = arr[0]
    return arr


def _select_channel(
    volumes: Dict[int, np.ndarray], channel: Optional[int]
) -> np.ndarray:
    if not volumes:
        raise ValueError("No channels loaded from input")
    if channel is None:
        return volumes[min(volumes)]
    if channel in volumes:
        return volumes[channel]
    if len(volumes) == 1:
        return next(iter(volumes.values()))
    raise ValueError(f"Channel {channel} not present; available: {sorted(volumes)}")
