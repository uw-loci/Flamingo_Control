"""Command-line entry point for PSF analysis.

    python -m py2flamingo.psf_analysis ACQ_FOLDER [ACQ_FOLDER ...] --bead-diameter-um 0.175
    python -m py2flamingo.psf_analysis BEADS.ome.tif --xy-um 0.254 --z-um 0.5

Each input is an image file or a Flamingo acquisition folder; every Z stack in
a folder is analyzed. Prints one line per stack (a comparison when there are
several): lateral FWHM in the brightest plane (X, Y) and at each axis's own
focus (X@foc, Y@foc), their focus offset along Z (X-Y, astigmatism), the
axial FWHM and the sheet thickness; then the light-sheet thickness across the field for each wavelength
and illumination side, pooled over all stacks.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from py2flamingo.psf_analysis.batch import (
    analyze_stack,
    inputs_from_paths,
    sheet_profiles,
)
from py2flamingo.psf_analysis.models import write_csv
from py2flamingo.psf_analysis.service import PSFSettings


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m py2flamingo.psf_analysis",
        description="Measure resolution (FWHM) and light-sheet thickness from bead stacks.",
    )
    p.add_argument(
        "inputs",
        nargs="+",
        help="Bead images (.tif/.npy/.zarr) or Flamingo acquisition folders",
    )
    p.add_argument(
        "--xy-um",
        type=float,
        default=None,
        help="XY pixel size in um (overrides the metadata)",
    )
    p.add_argument(
        "--z-um", type=float, default=None, help="Z step in um (overrides the metadata)"
    )
    p.add_argument(
        "--channel",
        type=int,
        default=None,
        help="Channel to analyze in multi-channel image files",
    )
    p.add_argument(
        "--csv", type=Path, default=None, help="Write per-bead rows to this CSV"
    )
    p.add_argument(
        "--bead-diameter-um",
        type=float,
        default=None,
        help="Bead diameter, to remove its size from the FWHM",
    )
    p.add_argument("--window-um", type=float, default=6.0, help="XY crop window (um)")
    p.add_argument(
        "--axial-window-um", type=float, default=30.0, help="Z crop window (um)"
    )
    p.add_argument(
        "--sheet-window-um",
        type=float,
        default=15.0,
        help="XY square over which bead light is summed for sheet thickness (um)",
    )
    p.add_argument(
        "--min-distance-px",
        type=int,
        default=10,
        help="Minimum separation between detected peaks (XY px)",
    )
    p.add_argument(
        "--threshold-rel",
        type=float,
        default=0.2,
        help="Detection threshold as fraction of the intensity range",
    )
    p.add_argument(
        "--min-separation-um",
        type=float,
        default=10.0,
        help="Reject beads with a neighbor closer than this (um)",
    )
    p.add_argument(
        "--sheet-axis",
        choices=("x", "y"),
        default=None,
        help="Image axis the light sheet travels along (default: found from the data)",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    return p


def _fmt(v, nd=2):
    return f"{v:.{nd}f}" if v is not None else "-"


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        stacks = inputs_from_paths(args.inputs, channel=args.channel)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    settings = PSFSettings(
        threshold_rel=args.threshold_rel,
        min_distance_px=args.min_distance_px,
        window_um=args.window_um,
        axial_window_um=args.axial_window_um,
        sheet_window_um=args.sheet_window_um,
        min_separation_um=args.min_separation_um,
        bead_diameter_um=args.bead_diameter_um,
    )
    results = []
    status = 0
    print(
        f"{'stack':48s} {'beads':>9s} {'X':>6s} {'Y':>6s} {'X@foc':>6s} {'Y@foc':>6s} "
        f"{'X-Y':>6s} {'Z (axial)':>9s} {'sheet':>6s}   medians, um"
    )
    for s in stacks:
        override = None
        if args.xy_um or args.z_um:
            z = args.z_um or s.voxel_um[0]
            xy = args.xy_um or s.voxel_um[2]
            override = (z, args.xy_um or s.voxel_um[1] or xy, xy)
        try:
            r = analyze_stack(s, settings, override)
        except (OSError, ValueError) as e:
            print(f"{s.label[:48]:48s} error: {e}")
            results.append(None)
            status = 1
            continue
        results.append(r)
        m = r.summary()
        print(
            f"{s.label[:48]:48s} {r.n_accepted:>4d}/{r.n_detected:<4d} "
            f"{_fmt(m['fwhm_x_um_median']):>6s} {_fmt(m['fwhm_y_um_median']):>6s} "
            f"{_fmt(m['focus_fwhm_x_um_median']):>6s} {_fmt(m['focus_fwhm_y_um_median']):>6s} "
            f"{_fmt(m['astigmatism_um_median']):>6s} "
            f"{_fmt(m['fwhm_z_um_median']):>9s} {_fmt(m['sheet_fwhm_um_median']):>6s}"
        )
        print(
            f"    voxel z {r.voxel_size_um[0]:.4g} um ({r.sources.get('z')}), "
            f"xy {r.voxel_size_um[2]:.4g} um ({r.sources.get('xy')})"
        )
        if args.bead_diameter_um:
            print(
                f"    corrected for {args.bead_diameter_um:g} um beads: X "
                f"{_fmt(m['fwhm_x_um_median_bead_corrected'])}, Y "
                f"{_fmt(m['fwhm_y_um_median_bead_corrected'])}, Z "
                f"{_fmt(m['fwhm_z_um_median_bead_corrected'])}"
            )
        for w in r.warnings:
            print(f"    caution: {w}")

    print(
        "\nLight-sheet thickness across the field (FWHM of each bead's summed light):"
    )
    for group, prof in sheet_profiles(stacks, results, axis=args.sheet_axis).items():
        text = (
            prof.describe() if prof else "fewer than 6 beads with a usable measurement"
        )
        print(f"  {group}: {text}")

    if args.csv:
        write_csv([r for r in results if r is not None], args.csv)
        print(f"\nWrote per-bead rows to {args.csv}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
