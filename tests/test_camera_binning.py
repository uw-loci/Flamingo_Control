"""Camera binning and the server clock, against the synthetic microscope.

Binning is set on the camera (server builds from 2026-11-13); the app keeps
the AOI and the tile field of view in sensor pixels, so a tile grid planned at
1x1 is the same grid at 2x2. The clock command is from the 2026-12-01 build.
"""

from __future__ import annotations

import unittest

from py2flamingo.configs import config_loader
from py2flamingo.core import server_layout as sl
from py2flamingo.services.camera_service import CameraService
from py2flamingo.testing import synthetic_microscope as synth
from tests.synthetic_scope_case import SyntheticScopeCase


class BinningCase(SyntheticScopeCase):
    layout = sl.LAYOUT_2026_12_01

    def setUp(self):
        super().setUp()
        self.addCleanup(sl.clear_active)
        self.addCleanup(setattr, config_loader, "_camera_aoi", None)
        config_loader._camera_aoi = None
        config_loader.invalidate_hardware_config()
        self.camera = CameraService(self.connection)

    def configure_scope(self, scope) -> None:
        scope.layout = self.layout
        scope.clock_behind_s = 26460.0  # 7 h 21 min, as on the rig


class TestBinning(BinningCase):
    def test_the_binning_is_read_and_set(self):
        self.assertTrue(self.camera.binning_available())
        self.assertEqual(self.camera.get_binning(), (1, 1))
        result = self.camera.set_binning(2)
        self.assertTrue(result["success"] and result["applied"], result)
        self.assertEqual(result["binning"], (2, 2))
        self.assertEqual((result["width"], result["height"]), (1024, 1024))
        self.assertEqual(self.scope.binning, (2, 2))

    def test_the_field_of_view_does_not_change_with_binning(self):
        self.camera.get_image_size()
        hw = config_loader.get_hardware_config()
        fov, sensor_px, image_px = (
            hw.fov_mm,
            hw.effective_pixel_size_um,
            hw.image_pixel_size_um,
        )
        self.assertEqual(image_px, sensor_px)

        self.camera.set_binning(2)
        hw = config_loader.get_hardware_config()
        self.assertEqual((hw.binning_x, hw.binning_y), (2, 2))
        # The AOI stays in sensor pixels, so the tile field is unchanged.
        self.assertEqual((hw.active_width_px, hw.active_height_px), (2048, 2048))
        self.assertAlmostEqual(hw.fov_mm, fov)
        self.assertEqual(hw.effective_pixel_size_um, sensor_px)
        # An image pixel covers two sensor pixels.
        self.assertAlmostEqual(hw.image_pixel_size_um, 2 * sensor_px)
        self.assertEqual((hw.image_width_px, hw.image_height_px), (1024, 1024))

    def test_the_resolved_field_of_view_does_not_change_with_binning(self):
        from types import SimpleNamespace

        from py2flamingo.configs.fov import resolve_fov_mm

        app = SimpleNamespace(camera_service=self.camera)
        before = resolve_fov_mm(app)
        self.camera.set_binning(2)
        self.assertAlmostEqual(resolve_fov_mm(app), before)

    def test_an_aoi_is_given_in_sensor_pixels_at_any_binning(self):
        self.camera.set_binning(2)
        result = self.camera.set_centered_aoi(1024, 2048)
        self.assertTrue(result["success"] and result["applied"], result)
        self.assertEqual((result["width"], result["height"]), (1024, 2048))
        # On the camera that is 512 x 1024 binned pixels.
        self.assertEqual(self.scope.image_shape, (1024, 512))
        hw = config_loader.get_hardware_config()
        self.assertEqual((hw.active_width_px, hw.active_height_px), (1024, 2048))

    def test_the_full_frame_aoi_works_at_2x2(self):
        # A workflow's "AOI width = 2048" must not be refused at 2x2.
        self.camera.set_binning(2)
        result = self.camera.set_centered_aoi(2048, 2048)
        self.assertTrue(result["success"] and result["applied"], result)
        self.assertEqual(self.scope.image_shape, (1024, 1024))

    def test_setting_binning_resets_the_aoi_to_the_full_frame(self):
        self.camera.set_centered_aoi(1024, 1024)
        self.camera.set_binning(2)
        hw = config_loader.get_hardware_config()
        self.assertEqual((hw.active_width_px, hw.active_height_px), (2048, 2048))

    def test_a_value_the_camera_cannot_use_is_refused_before_sending(self):
        result = self.camera.set_binning(3)
        self.assertFalse(result["success"])
        self.assertEqual(self.scope.binning, (1, 1))

    def test_a_reverted_set_is_reported_as_not_applied(self):
        # The scope reverts what it cannot arm with; make 4 such a value.
        original = self.scope._on_binning_set

        def revert(client, code, params, value, additional):
            params = list(params)
            params[3] = params[4] = 3
            original(client, code, params, value, additional)

        self.scope._on_binning_set = revert
        result = self.camera.set_binning(4)
        self.assertTrue(result["success"])
        self.assertFalse(result["applied"])
        self.assertTrue(result["reverted"])
        self.assertEqual(result["binning"], (1, 1))


class TestBinningOnAnOlderServer(BinningCase):
    layout = sl.LAYOUT_2026_10_06

    def test_there_is_no_binning_and_nothing_is_sent(self):
        self.assertFalse(self.camera.binning_available())
        self.assertEqual(self.camera.get_binning(), (1, 1))
        self.assertFalse(self.camera.set_binning(2)["success"])
        result = self.camera.set_centered_aoi(1024, 1024)
        self.assertTrue(result["applied"], result)
        self.assertIsNone(self.connection.server_clock)


class TestServerClock(BinningCase):
    def test_the_offset_is_reported_on_connect_without_setting(self):
        clock = self.connection.server_clock
        self.assertAlmostEqual(clock["offset_s"], 26460.0)
        self.assertFalse(clock["was_set"])
        self.assertEqual(self.scope.clock_behind_s, 26460.0)
        sent = self.scope.received(0x1015)[0]
        self.assertTrue(sent.additional_data)  # this computer's name

    def test_setting_is_only_done_when_asked(self):
        result = self.connection.sync_server_clock(set_clock=True)
        self.assertTrue(result["was_set"])
        self.assertEqual(self.scope.clock_behind_s, 0.0)
        again = self.connection.sync_server_clock(set_clock=True)
        self.assertFalse(again["was_set"])


if __name__ == "__main__":
    unittest.main()
