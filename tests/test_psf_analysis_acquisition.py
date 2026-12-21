"""PSF Analysis on Flamingo acquisition folders, and the light-sheet measurements.

Covers: voxel size from both metadata formats (ScopeSettings.txt on servers up
to 2026-10, SystemMetaData.txt after), with the file each value came from; one
stack per channel and illumination side; a Z-step disagreement warning; the
repeated-end-planes check; light-sheet thickness recovered while the bead also
blurs out of the detection focus; and the waist / Rayleigh-range fit.

Run: python -m pytest tests/test_psf_analysis_acquisition.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

pytest.importorskip("flamingo_stitcher")

from py2flamingo.psf_analysis import flamingo  # noqa: E402
from py2flamingo.psf_analysis import PSFAnalysisService, PSFSettings  # noqa: E402
from py2flamingo.psf_analysis.batch import (  # noqa: E402
    analyze_stack,
    inputs_from_paths,
    sheet_profiles,
)
from py2flamingo.psf_analysis.sheet import fit_sheet_profile  # noqa: E402

F = 2.0 * np.sqrt(2.0 * np.log(2.0))
MAG = 25.58
XY = 6.5 / MAG  # sensor pitch / magnification, as the stitcher computes it
Z_STEP = 0.5


def beads_with_defocus(
    shape=(80, 160, 160),
    vox=(Z_STEP, XY, XY),
    centers=None,
    sheet_fwhm=5.0,
    defocus_um=2.0,
    s0_um=0.34,
    amp=4e5,
    seed=0,
    sheet_fwhm_at=None,
    park_at=None,
    focus_x_um=0.0,
    focus_y_um=0.0,
    background=100.0,
):
    """Beads lit by a Gaussian sheet whose spot also widens out of focus.

    The lateral spot keeps its total light as it widens, as a real defocused
    bead does. ``sheet_fwhm_at(x_um)`` gives a position-dependent thickness;
    ``park_at`` repeats one plane from that index on (a stage that stopped).
    ``focus_x_um`` / ``focus_y_um`` put X and Y in focus at different depths
    relative to the bead (astigmatism).
    """
    rng = np.random.default_rng(seed)
    if centers is None:
        centers = [
            (40.3, 40.2, 40.7),
            (39.6, 40.5, 120.2),
            (40.1, 120.4, 40.3),
            (40.4, 119.7, 119.6),
        ]
    nz = shape[0]
    plane_z = np.arange(nz) * vox[0]
    if park_at is not None:
        plane_z = np.minimum(plane_z, park_at * vox[0])
    yy = np.arange(shape[1])[:, None] * vox[1]
    xx = np.arange(shape[2])[None, :] * vox[2]
    vol = np.full(shape, float(background))
    for c in centers:
        cz, cy, cx = c[0] * vox[0], c[1] * vox[1], c[2] * vox[2]
        fw = sheet_fwhm_at(cx) if sheet_fwhm_at else sheet_fwhm
        for i, zi in enumerate(plane_z):
            dz = zi - cz
            ill = np.exp(-dz * dz / (2 * (fw / F) ** 2))
            if ill < 1e-4:
                continue
            sx = s0_um * np.sqrt(1 + ((dz - focus_x_um) / defocus_um) ** 2)
            sy = s0_um * np.sqrt(1 + ((dz - focus_y_um) / defocus_um) ** 2)
            lat = np.exp(
                -((yy - cy) ** 2) / (2 * sy * sy) - ((xx - cx) ** 2) / (2 * sx * sx)
            )
            vol[i] += amp * ill * lat / (2 * np.pi * sx * sy) * vox[1] * vox[2]
    return rng.poisson(vol).astype(np.uint16)


def write_acquisition(
    root: Path,
    volumes,
    *,
    metadata="ScopeSettings",
    plane_spacing_um=Z_STEP,
    channel=2,
    z_decimals=4,
    stage_z_um=None,
):
    """A one-tile Flamingo acquisition; ``volumes`` maps side -> (Z, Y, X).

    ``z_decimals``: how Workflow.txt writes start/end Z in mm. ``stage_z_um``:
    per-plane stage Z written to an ImageTiming.txt, as the server records it.
    """
    root.mkdir(parents=True, exist_ok=True)
    if metadata == "ScopeSettings":
        (root / "ScopeSettings.txt").write_text(
            "<Scope Settings>\n  Microscope name = Liara\n"
            f"  Objective lens magnification = {MAG}\n</Scope Settings>\n"
        )
    else:
        (root / "SystemMetaData.txt").write_text(
            "<MetaData>\n  Version = 1.1\n  <Instrument>\n"
            "    <Microscope characteristics>\n      Name = Liara\n"
            "    </Microscope characteristics>\n    <Microscope Hardware>\n"
            "      <Detection>\n        <Detection 1>\n          <Detection lens>\n"
            f"            Magnification = {MAG}\n          </Detection lens>\n"
            "        </Detection 1>\n      </Detection>\n    </Microscope Hardware>\n"
            "  </Instrument>\n</MetaData>\n"
        )
    vol0 = next(iter(volumes.values()))
    nz, h, w = vol0.shape
    folder = root / "X1.00_Y2.00"
    folder.mkdir()
    z0 = 10.0
    z1 = z0 + (nz - 1) * Z_STEP / 1000.0
    (folder / "Workflow.txt").write_text(
        "<Workflow Settings>\n  <Start Position>\n"
        f"    Z (mm) = {z0:.{z_decimals}f}\n  </Start Position>\n  <End Position>\n"
        f"    Z (mm) = {z1:.{z_decimals}f}\n  </End Position>\n"
        f"  AOI width = {w}\n  AOI height = {h}\n"
        f"  Plane spacing (um) = {plane_spacing_um:.3f}\n</Workflow Settings>\n"
    )
    for side, vol in volumes.items():
        name = (
            f"S000_t000000_V000_R0000_X000_Y000_C{channel:02d}_I{side}_D1_P{nz:05d}.raw"
        )
        np.ascontiguousarray(vol, dtype=np.uint16).tofile(folder / name)
        if stage_z_um is not None:
            lines = [
                "Index     Stage  WaitForImage    QueueImage  UpdateClient      "
                "Stage Positions (x = 1, y = 2, z = 3, r = 4)     CycleTime"
            ]
            for i, z in enumerate(stage_z_um):
                lines.append(
                    f"{i:5d}         5        102555          1857             0    "
                    f"1=2.4149461 2=3.0749638 3={z / 1000.0:.7f} 4=118.8795        109000"
                )
            timing = folder / name.replace(".raw", "_ImageTiming.txt")
            timing.write_text("\n".join(lines) + "\n")
    return root


# ---- reading the acquisition --------------------------------------------


@pytest.mark.parametrize("metadata", ["ScopeSettings", "SystemMetaData"])
def test_voxel_size_and_sources_from_either_metadata_format(tmp_path, metadata):
    acq = write_acquisition(
        tmp_path / "acq", {0: beads_with_defocus()}, metadata=metadata
    )
    stacks, info = flamingo.list_stacks(acq)
    assert len(stacks) == 1
    s = stacks[0]
    assert s.voxel_um == pytest.approx((Z_STEP, XY, XY), rel=1e-3)
    assert f"{metadata}.txt" in s.sources["xy"]
    assert "Workflow.txt" in s.sources["z"]
    assert info["microscope"] == "Liara"
    assert s.load().shape == (80, 160, 160)


def test_each_illumination_side_is_its_own_stack(tmp_path):
    v = beads_with_defocus()
    acq = write_acquisition(tmp_path / "acq", {0: v, 1: v})
    stacks = inputs_from_paths([acq])
    assert [s.group for s in stacks] == [f"{s.label.split(', ', 1)[1]}" for s in stacks]
    assert any("left (I0)" in s.label for s in stacks)
    assert any("right (I1)" in s.label for s in stacks)
    assert len({s.group for s in stacks}) == 2


def test_z_step_disagreement_is_reported(tmp_path):
    acq = write_acquisition(
        tmp_path / "acq", {0: beads_with_defocus()}, plane_spacing_um=0.6
    )
    s = flamingo.list_stacks(acq)[0][0]
    assert s.voxel_um[0] == pytest.approx(0.6)
    assert any("Z step" in w for w in s.warnings)


def test_analyze_an_acquisition_end_to_end(tmp_path):
    acq = write_acquisition(tmp_path / "acq", {0: beads_with_defocus()})
    stack = inputs_from_paths([acq])[0]
    result = analyze_stack(stack, PSFSettings(min_separation_um=5))
    assert result.n_accepted == 4
    assert "ScopeSettings.txt" in result.sources["xy"]
    assert result.summary()["sheet_fwhm_um_median"] == pytest.approx(5.0, rel=0.05)


def test_command_line_on_an_acquisition(tmp_path, capsys):
    from py2flamingo.psf_analysis.__main__ import main

    acq = write_acquisition(tmp_path / "acq", {0: beads_with_defocus()})
    out_csv = tmp_path / "beads.csv"
    assert (
        main(
            [
                str(acq),
                "--min-separation-um",
                "5",
                "--bead-diameter-um",
                "0.175",
                "--csv",
                str(out_csv),
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out
    assert "ScopeSettings.txt" in printed and "Light-sheet thickness" in printed
    assert "sheet_fwhm_um" in out_csv.read_text().splitlines()[0]


# ---- repeated planes at the end of a stack ------------------------------


def _scattered_beads(n=120, park_at=None, seed=0):
    rng = np.random.default_rng(seed)
    centers = list(
        zip(rng.uniform(-10, 90, n), rng.uniform(8, 152, n), rng.uniform(8, 152, n))
    )
    return beads_with_defocus(
        shape=(80, 160, 160),
        centers=centers,
        park_at=park_at,
        defocus_um=6.0,
        seed=seed,
    )


def test_a_stage_that_stopped_early_is_detected():
    assert flamingo.repeated_end_planes(_scattered_beads(park_at=60)) == 19


def test_a_normal_stack_has_no_repeated_planes():
    assert flamingo.repeated_end_planes(_scattered_beads()) == 0


def test_empty_planes_at_the_end_are_not_called_repeated():
    vol = beads_with_defocus(
        shape=(80, 160, 160), centers=[(20, 40, 40), (22, 120, 120), (18, 40, 120)]
    )
    assert flamingo.repeated_end_planes(vol) == 0


def test_repeated_planes_reach_the_results_as_a_warning(tmp_path):
    acq = write_acquisition(tmp_path / "acq", {0: _scattered_beads(park_at=60)})
    result = analyze_stack(inputs_from_paths([acq])[0], PSFSettings())
    assert any("19 of 80 planes" in w for w in result.warnings)


# ---- light-sheet thickness ----------------------------------------------


@pytest.mark.parametrize("defocus_um", [1.5, 8.0])
def test_sheet_thickness_is_recovered_while_the_bead_defocuses(defocus_um):
    vol = beads_with_defocus(sheet_fwhm=6.0, defocus_um=defocus_um)
    result = PSFAnalysisService().analyze(
        vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5)
    )
    s = result.summary()
    assert s["sheet_fwhm_um_median"] == pytest.approx(6.0, rel=0.03)
    # The peak-voxel axial profile is illumination x detection: narrower.
    assert s["fwhm_z_um_median"] < s["sheet_fwhm_um_median"]


def test_a_summing_window_too_small_for_the_defocus_is_flagged():
    vol = beads_with_defocus(sheet_fwhm=8.0, defocus_um=0.4)
    result = PSFAnalysisService().analyze(
        vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5, sheet_window_um=2.0)
    )
    flags = {b.sheet_flag for b in result.accepted}
    assert flags and all(f and "summing window" in f for f in flags)


def test_waist_and_rayleigh_range_across_the_field():
    rng = np.random.default_rng(4)
    grid = [
        (
            40 + rng.uniform(-1, 1),
            20 + 30 * j + rng.uniform(-2, 2),
            20 + 30 * i + rng.uniform(-2, 2),
        )
        for i in range(6)
        for j in range(6)
    ]
    waist, at, zr = 4.0, 20.0, 25.0  # um
    vol = beads_with_defocus(
        shape=(80, 200, 200),
        centers=grid,
        defocus_um=6.0,
        sheet_fwhm_at=lambda x: waist * np.sqrt(1 + ((x - at) / zr) ** 2),
    )
    result = PSFAnalysisService().analyze(
        vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5, sheet_window_um=5)
    )
    prof = sheet_profiles([type("S", (), {"group": "561"})()], [result])["561"]
    assert prof is not None and not prof.flat and prof.axis == "x"
    assert prof.waist_fwhm_um == pytest.approx(waist, rel=0.08)
    assert prof.waist_position_um == pytest.approx(at, abs=3.0)
    assert prof.rayleigh_range_um == pytest.approx(zr, rel=0.15)


def test_a_flat_sheet_has_no_waist():
    pts = [
        (x, y, 4.0 * (1 + 0.02 * np.sin(x + y)))
        for x in range(0, 500, 60)
        for y in (50, 300)
    ]
    prof = fit_sheet_profile(pts)
    assert prof.flat and prof.waist_fwhm_um is None


def test_too_few_beads_gives_no_profile():
    assert fit_sheet_profile([(0, 0, 4.0)] * 5) is None


def test_bead_size_correction_is_small_for_175_nm_beads():
    from py2flamingo.psf_analysis import bead_corrected_fwhm

    assert bead_corrected_fwhm(0.8, 0.175) == pytest.approx(0.7947, abs=1e-3)
    assert bead_corrected_fwhm(5.0, 0.175) == pytest.approx(4.9991, abs=1e-3)
    assert bead_corrected_fwhm(0.8, None) == 0.8


# ---- Z step from the stage positions the server recorded ------------------


def test_z_step_comes_from_the_recorded_stage_positions(tmp_path):
    rng = np.random.default_rng(0)
    # Readings jitter plane to plane but average just under the requested
    # 0.5 um, as on Liara (0.2495-0.2501 um against 0.25 requested).
    z = 9228.97 + np.arange(80) * 0.4996 + rng.normal(0, 0.05, 80)
    acq = write_acquisition(tmp_path / "acq", {0: beads_with_defocus()}, stage_z_um=z)
    s = flamingo.list_stacks(acq)[0][0]
    assert s.voxel_um[0] == pytest.approx(0.4996, abs=0.002)
    assert "ImageTiming.txt" in s.sources["z"]
    assert not any("Z step" in w for w in s.warnings)


def test_rounded_workflow_positions_are_not_a_disagreement(tmp_path):
    # Workflow.txt writes Z to 0.001 mm; over 80 planes that alone moves the
    # start/end/plane-count step by up to 1.3%.
    acq = write_acquisition(tmp_path / "acq", {0: beads_with_defocus()}, z_decimals=3)
    s = flamingo.list_stacks(acq)[0][0]
    assert not any("Z step" in w for w in s.warnings)


def test_a_stage_that_stopped_shows_in_its_recorded_positions(tmp_path):
    z = 10000.0 + np.minimum(np.arange(80), 60) * Z_STEP
    acq = write_acquisition(tmp_path / "acq", {0: beads_with_defocus()}, stage_z_um=z)
    s = flamingo.list_stacks(acq)[0][0]
    assert any("19" in w and "stage" in w.lower() for w in s.warnings), s.warnings


# ---- the sheet-window check must not fire on noise ----------------------


def test_dim_beads_with_an_adequate_window_are_not_flagged():
    flags = []
    for seed in range(4):
        vol = beads_with_defocus(
            shape=(80, 200, 200),
            sheet_fwhm=4.0,
            defocus_um=3.0,
            amp=2e4,
            background=106.0,
            seed=seed,
            centers=[
                (40.3, 50.2, 50.7),
                (39.6, 50.5, 150.2),
                (40.1, 150.4, 50.3),
                (40.4, 149.7, 149.6),
            ],
        )
        result = PSFAnalysisService().analyze(
            vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5, sheet_window_um=15)
        )
        flags += [b.sheet_flag for b in result.accepted]
    assert not any(f and "too small" in f for f in flags), flags


# ---- astigmatism: each axis at its own focus ----------------------------


def test_x_and_y_measured_at_their_own_focus():
    vol = beads_with_defocus(
        shape=(80, 160, 160),
        sheet_fwhm=6.0,
        defocus_um=1.5,
        focus_x_um=1.3,
        focus_y_um=-1.3,
    )
    result = PSFAnalysisService().analyze(
        vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5)
    )
    s = result.summary()
    best = 0.34 * F  # s0 as a FWHM
    assert s["focus_fwhm_x_um_median"] == pytest.approx(best, rel=0.12)
    assert s["focus_fwhm_y_um_median"] == pytest.approx(best, rel=0.12)
    assert s["astigmatism_um_median"] == pytest.approx(2.6, abs=0.3)
    # At the brightest plane, between the two foci, X reads wider.
    assert s["fwhm_x_um_median"] > 1.2 * best


def test_no_astigmatism_gives_no_offset():
    vol = beads_with_defocus(shape=(80, 160, 160), sheet_fwhm=6.0, defocus_um=1.5)
    s = (
        PSFAnalysisService()
        .analyze(vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5))
        .summary()
    )
    assert abs(s["astigmatism_um_median"]) < 0.3


# ---- profiles cut off by the end of a short stack -----------------------


def test_beads_cut_off_by_the_end_of_the_stack_do_not_count_in_z():
    # A 40-plane stack is shorter than the 30 um Z window; a bead 1 um from
    # the last plane has half its axial profile missing.
    vol = beads_with_defocus(
        shape=(40, 160, 160),
        sheet_fwhm=5.0,
        defocus_um=3.0,
        centers=[(20.2, 40.2, 40.7), (37.8, 40.5, 120.2), (19.6, 120.4, 40.3)],
    )
    result = PSFAnalysisService().analyze(
        vol, (Z_STEP, XY, XY), PSFSettings(min_separation_um=5)
    )
    by_z = {round(b.centroid_voxel[0]): b for b in result.accepted}
    edge = by_z[38]
    assert edge.fwhm_z_um is None
    assert edge.sheet_flag and "end of the stack" in edge.sheet_flag
    assert by_z[20].fwhm_z_um is not None


def test_a_waist_outside_the_field_is_described_as_a_gradient():
    pts = [(x, y, 3.0 + 0.0026 * x) for x in range(60, 440, 30) for y in (50.0, 300.0)]
    prof = fit_sheet_profile(pts)
    assert prof.waist_outside_field
    text = prof.describe()
    assert "Rayleigh range" not in text.split(".")[0]
    assert "changes across the field" in text
