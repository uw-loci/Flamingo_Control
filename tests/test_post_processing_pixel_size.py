"""The stitching node never invents a pixel size.

It used to fall back to the hardware config's value, then 0.406, so data from a
different objective was stitched at the wrong scale with nothing to say so.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from py2flamingo.pipeline.engine.node_runners.post_processing_runner import (
    PostProcessingRunner,
)
from py2flamingo.testing.phantom_dataset import write_raw_acquisition


def _config_for(acq: Path, node_config: dict):
    """Run the node with the stitcher stubbed; return the StitchingConfig it built."""
    seen = {}

    class FakePipeline:
        def __init__(self, config, **_kw):
            seen["config"] = config

        def run(self, *_a, **_k):
            return acq / "stitched"

    runner = PostProcessingRunner.__new__(PostProcessingRunner)
    runner._get_input = lambda *_a: str(acq)
    runner._set_output = lambda *_a: None
    node = SimpleNamespace(config=node_config)
    with mock.patch("py2flamingo.stitching.pipeline.StitchingPipeline", FakePipeline):
        runner.run(node, None, SimpleNamespace())
    return seen["config"]


@pytest.fixture
def acq(tmp_path):
    return write_raw_acquisition(
        tmp_path / "acq",
        grid=(1, 1),
        n_planes=2,
        channels=(1,),
        frame_size=(32, 32),
        pixel_size_um=0.5,
    )


@pytest.mark.parametrize("node_config", [{}, {"pixel_size_um": 0.0}])
def test_unset_pixel_size_comes_from_the_acquisition(acq, node_config):
    config = _config_for(acq, node_config)
    assert config.pixel_size_um == pytest.approx(0.5, abs=1e-3)
    assert config.auto_pixel_size is True


def test_a_typed_pixel_size_is_used_as_typed(acq):
    config = _config_for(acq, {"pixel_size_um": 1.25})
    assert config.pixel_size_um == 1.25
    assert config.auto_pixel_size is False


def test_nothing_to_derive_from_stops_the_node(acq):
    (acq / "ScopeSettings.txt").unlink()
    with pytest.raises(ValueError, match="pixel size"):
        _config_for(acq, {})
