"""PSF Analysis at the edges of its input: file layouts, units, dtypes, bad values.

Each case here was a silent wrong answer or a crash in a stress run of the
original package (2026-12-18): a plain multi-page TIFF analyzed as one plane,
an OME-TIFF in nanometers read as micrometers, an RGB image analyzed as a
stack, a zero Z step dividing by zero, a saturated bead reported as accurate.

Run: python -m pytest tests/test_psf_analysis_limits.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

tifffile = pytest.importorskip("tifffile")

from py2flamingo.psf_analysis import (  # noqa: E402
    PSFAnalysisService,
    PSFSettings,
    load_volume,
)

FWHM_PER_SIGMA = 2.0 * np.sqrt(2.0 * np.log(2.0))
VOX = (0.5, 0.254, 0.254)  # (z, y, x) um: Liara-like XY, fine Z step
TRUE = (5.0, 0.8, 0.8)  # axial, lateral FWHM in um


def bead_stack(
    shape=(80, 160, 160),
    vox=VOX,
    fwhm=TRUE,
    centers=None,
    amp=10000.0,
    bg=200.0,
    noise=20.0,
    seed=0,
    dtype=np.uint16,
):
    """Gaussian beads of known FWHM, sampled at voxel centers."""
    if centers is None:
        centers = [
            (40.2, 40.3, 40.6),
            (40.0, 40.0, 120.4),
            (39.7, 120.5, 40.1),
            (40.4, 119.6, 119.9),
        ]
    rng = np.random.default_rng(seed)
    axes = [np.arange(n, dtype=np.float64) for n in shape]
    sig = [f / FWHM_PER_SIGMA / v for f, v in zip(fwhm, vox)]
    vol = np.full(shape, bg)
    for c in centers:
        p = [np.exp(-((a - cc) ** 2) / (2 * s * s)) for a, s, cc in zip(axes, sig, c)]
        vol += amp * p[0][:, None, None] * p[1][None, :, None] * p[2][None, None, :]
    vol += rng.normal(0, noise, shape)
    if np.issubdtype(dtype, np.integer):
        info = np.iinfo(dtype)
        vol = np.clip(np.round(vol), info.min, info.max)
    return vol.astype(dtype)


# ---- loading: every plane, the right units, no color --------------------


@pytest.mark.parametrize("kind", ["plain", "pages", "imagej_no_axes"])
def test_multipage_tiff_keeps_every_plane(tmp_path, kind):
    vol = bead_stack(shape=(12, 40, 50))
    path = tmp_path / f"{kind}.tif"
    if kind == "plain":
        tifffile.imwrite(path, vol)
    elif kind == "pages":
        tifffile.imwrite(path, vol, metadata=None)
    else:
        tifffile.imwrite(path, vol, imagej=True)
    loaded, _ = load_volume(path)
    assert loaded.shape == (12, 40, 50)


def test_ome_tiff_in_nanometers_is_converted(tmp_path):
    path = tmp_path / "nm.ome.tif"
    tifffile.imwrite(
        path,
        bead_stack(shape=(6, 20, 20)),
        metadata={
            "axes": "ZYX",
            "PhysicalSizeX": 254,
            "PhysicalSizeXUnit": "nm",
            "PhysicalSizeY": 254,
            "PhysicalSizeYUnit": "nm",
            "PhysicalSizeZ": 500,
            "PhysicalSizeZUnit": "nm",
        },
    )
    _, voxel = load_volume(path)
    assert voxel == pytest.approx((0.5, 0.254, 0.254))


def test_imagej_tiff_gives_xy_from_resolution(tmp_path):
    path = tmp_path / "ij.tif"
    tifffile.imwrite(
        path,
        bead_stack(shape=(6, 20, 20)),
        imagej=True,
        resolution=(1 / 0.254, 1 / 0.254),
        metadata={"spacing": 0.5, "unit": "um", "axes": "ZYX"},
    )
    _, voxel = load_volume(path)
    assert voxel == pytest.approx((0.5, 0.254, 0.254))


def test_imagej_pixel_units_are_not_micrometers(tmp_path):
    path = tmp_path / "px.tif"
    tifffile.imwrite(
        path,
        bead_stack(shape=(6, 20, 20)),
        imagej=True,
        metadata={"spacing": 1.0, "unit": "pixel", "axes": "ZYX"},
    )
    _, voxel = load_volume(path)
    assert voxel == (None, None, None)


@pytest.mark.parametrize("shape", [(40, 50, 3), (6, 40, 50, 3)])
def test_rgb_tiff_is_refused(tmp_path, shape):
    path = tmp_path / "rgb.tif"
    tifffile.imwrite(path, np.zeros(shape, np.uint8), photometric="rgb")
    with pytest.raises(ValueError, match="color"):
        load_volume(path)


def test_rgb_npy_is_refused(tmp_path):
    path = tmp_path / "rgb.npy"
    np.save(path, np.zeros((40, 50, 3), np.uint8))
    with pytest.raises(ValueError, match="color"):
        load_volume(path)


# ---- analysis inputs ------------------------------------------------------


@pytest.mark.parametrize(
    "voxel",
    [
        (0.0, 0.254, 0.254),
        (-0.5, 0.254, 0.254),
        (float("nan"), 0.254, 0.254),
        (0.5, 0.0, 0.254),
    ],
)
def test_bad_voxel_size_is_refused_with_a_message(voxel):
    with pytest.raises(ValueError, match="voxel size"):
        PSFAnalysisService().analyze(bead_stack(shape=(20, 40, 40)), voxel)


def test_boolean_mask_is_refused():
    with pytest.raises(ValueError, match="mask"):
        PSFAnalysisService().analyze(bead_stack() > 3000, VOX)


def test_nan_voxels_do_not_hide_the_beads():
    vol = bead_stack().astype(np.float32)
    vol[0, 0, :10] = np.nan
    result = PSFAnalysisService().analyze(vol, VOX, PSFSettings(axial_window_um=20))
    assert result.n_accepted >= 3


@pytest.mark.parametrize(
    "dtype", [np.uint8, np.uint16, np.int32, np.float32, np.float64]
)
def test_dtypes_give_the_same_answer(dtype):
    amp = 200.0 if dtype == np.uint8 else 10000.0
    noise = 2.0 if dtype == np.uint8 else 20.0
    vol = bead_stack(dtype=dtype, amp=amp, bg=20.0, noise=noise)
    result = PSFAnalysisService().analyze(vol, VOX, PSFSettings(axial_window_um=20))
    s = result.summary()
    assert result.n_accepted >= 3
    assert s["fwhm_x_um_median"] == pytest.approx(TRUE[1], rel=0.05)
    assert s["fwhm_z_um_median"] == pytest.approx(TRUE[0], rel=0.05)


def test_saturated_beads_are_rejected():
    vol = bead_stack(amp=80000.0)  # clips at 65535
    assert (vol == 65535).sum() > 10
    result = PSFAnalysisService().analyze(vol, VOX, PSFSettings(axial_window_um=20))
    assert result.n_accepted == 0
    assert {b.reject_reason for b in result.beads} >= {"saturated"}


def test_axial_window_is_separate_and_large_enough():
    vol = bead_stack(
        shape=(120, 160, 160),
        fwhm=(10.0, 0.8, 0.8),
        centers=[
            (60.2, 40.3, 40.6),
            (60.0, 40.0, 120.4),
            (59.7, 120.5, 40.1),
            (60.4, 119.6, 119.9),
        ],
        amp=1500,
        noise=40,
    )
    result = PSFAnalysisService().analyze(vol, VOX)  # defaults
    assert result.summary()["fwhm_z_um_median"] == pytest.approx(10.0, rel=0.10)


def test_a_neighbor_close_in_z_is_seen_with_coarse_z_steps():
    # Z step 2 um: a 10-pixel peak distance would be 20 um in Z and hide this
    # neighbor 8 um away, leaving its light inside the other bead's Z profile.
    vox = (2.0, 0.254, 0.254)
    vol = bead_stack(
        shape=(60, 120, 120),
        vox=vox,
        fwhm=(3.0, 0.8, 0.8),
        centers=[(20, 60, 60), (24, 60.3, 60.2), (40, 30, 90)],
    )
    result = PSFAnalysisService().analyze(
        vol, vox, PSFSettings(min_separation_um=10, axial_window_um=12)
    )
    near = [b for b in result.beads if abs(b.centroid_voxel[2] - 60) < 3]
    assert len(near) == 2
    assert all(b.reject_reason == "crowded" for b in near)


def test_crowding_counts_beads_beyond_the_max_beads_cap():
    vol = bead_stack(
        shape=(40, 160, 160), centers=[(20, 80, 80), (20, 80, 92)], amp=10000
    )
    vol = vol.astype(np.float64)
    result = PSFAnalysisService().analyze(
        vol, VOX, PSFSettings(max_beads=1, axial_window_um=20)
    )
    assert [b.reject_reason for b in result.beads] == ["crowded"]


def test_memory_stays_near_the_input_size():
    # A full camera frame stack: the working copy must scale as one float32
    # copy of the input plus fixed-size slabs, not several full copies (the
    # original code peaked at 7x the input).
    import tracemalloc

    rng = np.random.default_rng(0)
    vol = rng.integers(180, 220, size=(100, 1024, 1024), dtype=np.uint16)
    small = bead_stack(shape=(40, 64, 64), centers=[(20, 32, 32)])
    for z, y, x in [(30, 200, 200), (30, 200, 800), (60, 800, 500)]:
        vol[z - 20 : z + 20, y - 32 : y + 32, x - 32 : x + 32] = small
    tracemalloc.start()
    PSFAnalysisService().analyze(vol, VOX, PSFSettings(axial_window_um=20))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 3.0 * vol.nbytes, f"{peak / vol.nbytes:.1f}x the input"


def test_peak_search_does_not_redo_work_for_a_long_z_footprint(monkeypatch):
    # A 0.25 um Z step makes the peak-suppression box 21 planes deep. The
    # first slab version filtered 2-plane slabs each padded by 20 planes, 11x
    # the work on a real 2048x2048 stack (140 s). Sparse beads need only the
    # blocks around them.
    from scipy import ndimage

    seen = []
    real = ndimage.maximum_filter

    def counting(arr, *a, **k):
        seen.append(arr.size)
        return real(arr, *a, **k)

    monkeypatch.setattr(ndimage, "maximum_filter", counting)
    vox = (0.25, 0.254, 0.254)
    vol = bead_stack(
        shape=(72, 512, 512),
        vox=vox,
        centers=[(36, 100, 100), (36, 400, 120), (30, 250, 400)],
    )
    result = PSFAnalysisService().analyze(vol, vox, PSFSettings(axial_window_um=15))
    assert result.n_detected == 3
    assert (
        sum(seen) < 0.5 * vol.size
    ), f"{sum(seen) / vol.size:.1f}x the volume filtered"
