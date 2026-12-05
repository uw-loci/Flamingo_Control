"""Stitched output folders are found under the current and the old metadata name."""

from py2flamingo.visualization.stitch_metadata_file import (
    OLD_STITCH_METADATA_NAME,
    STITCH_METADATA_NAME,
    find_stitch_metadata,
)


def test_current_name_only(tmp_path):
    (tmp_path / "stitching_configuration.json").write_text("{}")
    assert find_stitch_metadata(tmp_path) == tmp_path / STITCH_METADATA_NAME


def test_old_name_only(tmp_path):
    (tmp_path / "stitch_metadata.json").write_text("{}")
    assert find_stitch_metadata(tmp_path) == tmp_path / OLD_STITCH_METADATA_NAME


def test_both_present_the_current_name_wins(tmp_path):
    (tmp_path / "stitch_metadata.json").write_text("{}")
    (tmp_path / "stitching_configuration.json").write_text("{}")
    assert find_stitch_metadata(str(tmp_path)) == tmp_path / STITCH_METADATA_NAME


def test_neither(tmp_path):
    assert find_stitch_metadata(tmp_path) is None
