"""psf_analysis: resolution (FWHM) and light-sheet thickness from 3-D bead images.

Self-contained package: numpy, scipy and tifffile, plus flamingo-stitcher for
reading Flamingo acquisition folders (``flamingo.py``). No other py2flamingo
imports and no Qt, so it is testable on its own, runs from the command line
(``python -m py2flamingo.psf_analysis``) and can move to its own repository.

Reports, per bead:
  * the system PSF FWHM along X, Y and Z, from a line through the peak voxel;
    the Z value is the axial resolution;
  * the light-sheet thickness: the FWHM of the bead's background-subtracted
    light summed over each plane, against Z. Detection defocus spreads a bead's
    light but keeps it, so this curve follows the illumination alone, as in
    Planchon et al. 2011 (Nat Methods, doi:10.1038/nmeth.1586).
Across beads (``sheet.py``): the waist thickness, its position and the Rayleigh
range for each wavelength and illumination side.

Public API::

    from py2flamingo.psf_analysis import (
        PSFAnalysisService, PSFSettings, PSFResult, PSFBead, AxisFit, load_volume,
        fit_sheet_profile, write_csv,
    )

Credit: the analysis reimplements the approach of mesoSPIM-PSFanalysis
(https://github.com/mesoSPIM/mesoSPIM-PSFanalysis, MIT), itself derived from Nick
Sofroniew's ``psf`` (https://github.com/sofroniewn/psf, MIT). See ``NOTICE``.
"""

from py2flamingo.psf_analysis.io import load_volume
from py2flamingo.psf_analysis.models import (
    AxisFit,
    PSFBead,
    PSFResult,
    bead_corrected_fwhm,
    write_csv,
)
from py2flamingo.psf_analysis.service import PSFAnalysisService, PSFSettings
from py2flamingo.psf_analysis.sheet import SheetProfile, fit_sheet_profile

__all__ = [
    "PSFAnalysisService",
    "PSFSettings",
    "PSFResult",
    "PSFBead",
    "AxisFit",
    "load_volume",
    "bead_corrected_fwhm",
    "write_csv",
    "SheetProfile",
    "fit_sheet_profile",
]
