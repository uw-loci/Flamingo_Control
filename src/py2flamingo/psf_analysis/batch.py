"""Analyze several bead stacks: image files and Flamingo acquisition folders.

Used by both the command line and the dialog, so they report the same things:
each stack's voxel size with its source, a repeated-planes check, the bead
results, and one light-sheet profile per wavelength and illumination side
pooled over every stack.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from py2flamingo.psf_analysis.io import load_volume
from py2flamingo.psf_analysis.models import PSFResult
from py2flamingo.psf_analysis.service import PSFAnalysisService, PSFSettings
from py2flamingo.psf_analysis.sheet import SheetProfile, fit_sheet_profile, sheet_points

logger = logging.getLogger(__name__)


@dataclass
class StackInput:
    """One Z stack to analyze, and what is known about it before loading.

    Attributes:
        label: name shown in tables.
        loader: returns the (Z, Y, X) volume.
        voxel_um: (z, y, x) in um; None entries are unknown.
        sources: where each voxel size came from, keyed "xy" and "z".
        group: key for pooling sheet measurements, e.g. "561 nm, left (I0)";
            beads are pooled only within one group.
        warnings: cautions found before analysis.
    """

    label: str
    loader: Callable[[], np.ndarray] = field(repr=False)
    voxel_um: Tuple[Optional[float], Optional[float], Optional[float]]
    sources: Dict[str, str]
    group: str = "all"
    warnings: List[str] = field(default_factory=list)


def inputs_from_paths(
    paths: Sequence, channel: Optional[int] = None
) -> List[StackInput]:
    """Stacks from image files and acquisition folders, in the given order.

    Args:
        paths: image files (.tif/.npy/.zarr) and Flamingo acquisition folders.
        channel: for multi-channel image files, which channel.

    Raises:
        ValueError: a folder that is not a Flamingo acquisition (and not Zarr).
    """
    from py2flamingo.psf_analysis import flamingo

    out: List[StackInput] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir() and p.suffix.lower() != ".zarr":
            stacks, info = flamingo.list_stacks(p)
            for s in stacks:
                group = s.label.split(", ", 1)[1] if ", " in s.label else "all"
                out.append(
                    StackInput(
                        label=f"{p.name}: {s.label}",
                        loader=s.load,
                        voxel_um=s.voxel_um,
                        sources=dict(s.sources),
                        group=group,
                        warnings=list(s.warnings),
                    )
                )
            continue
        cache: Dict[str, Tuple[np.ndarray, tuple]] = {}

        def _load(p=p, cache=cache):
            # Hand over the volume read for its metadata once, then forget it,
            # so several large stacks are not all held in memory.
            if "v" in cache:
                return cache.pop("v")[0]
            return load_volume(p, channel=channel)[0]

        vol, voxel = load_volume(p, channel=channel)
        cache["v"] = (vol, voxel)
        src = "image file metadata"
        out.append(
            StackInput(
                label=p.name,
                loader=_load,
                voxel_um=voxel,
                sources={
                    "xy": src if voxel[2] else "not in the file",
                    "z": src if voxel[0] else "not in the file",
                },
            )
        )
    return out


def analyze_stack(
    stack: StackInput,
    settings: PSFSettings,
    voxel_um: Optional[Tuple[float, float, float]] = None,
) -> PSFResult:
    """Load one stack, check for repeated end planes, and analyze it.

    Args:
        stack: what to analyze.
        settings: analysis settings.
        voxel_um: (z, y, x) overriding the stack's own values.

    Raises:
        ValueError: a voxel size is unknown and none was given.
    """
    from py2flamingo.psf_analysis.flamingo import repeated_end_planes

    voxel = voxel_um or stack.voxel_um
    missing = [
        n for n, v in zip(("Z step", "Y pixel size", "X pixel size"), voxel) if not v
    ]
    if missing:
        raise ValueError(f"{stack.label}: {', '.join(missing)} unknown; enter it")
    volume = stack.loader()
    warnings = list(stack.warnings)
    repeats = repeated_end_planes(volume)
    if repeats:
        warnings.append(
            f"The last {repeats} of {volume.shape[0]} planes show no movement between "
            f"them: the stage may have stopped early, which makes the real Z step "
            f"smaller than recorded and the axial numbers too large."
        )
    result = PSFAnalysisService().analyze(volume, voxel, settings)
    result.label = stack.label
    result.sources = dict(stack.sources)
    if voxel_um:
        result.sources = {"xy": "entered", "z": "entered"}
    result.warnings = warnings
    return result


def sheet_profiles(
    stacks: Sequence[StackInput],
    results: Sequence[PSFResult],
    axis: Optional[str] = None,
) -> Dict[str, Optional[SheetProfile]]:
    """One pooled light-sheet profile per group (wavelength and side)."""
    groups: Dict[str, List[PSFResult]] = {}
    for s, r in zip(stacks, results):
        if r is not None:
            groups.setdefault(s.group, []).append(r)
    return {
        g: fit_sheet_profile(sheet_points(rs), axis=axis) for g, rs in groups.items()
    }
