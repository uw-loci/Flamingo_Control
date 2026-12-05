"""Find the file that describes a stitched output folder.

The stitcher writes ``stitching_configuration.json``: the run's geometry and
store name, and the settings it used. Releases up to 0.14.1 called the same file
``stitch_metadata.json``, and output folders already on disk keep that name, so
both are accepted, the current name first.
"""

from pathlib import Path
from typing import Optional, Union

STITCH_METADATA_NAME = "stitching_configuration.json"
OLD_STITCH_METADATA_NAME = "stitch_metadata.json"
STITCH_METADATA_NAMES = (STITCH_METADATA_NAME, OLD_STITCH_METADATA_NAME)


def find_stitch_metadata(output_dir: Union[str, Path]) -> Optional[Path]:
    """The metadata file of a stitched output folder, or None.

    :param output_dir: folder to look in.
    :returns: the current-named file if present, else the old-named one.
    """
    for name in STITCH_METADATA_NAMES:
        candidate = Path(output_dir) / name
        if candidate.is_file():
            return candidate
    return None
