"""
The client must know which command numbering the connected server uses.

The 2026-10-06 server build removed six COMMON commands and so renumbered
fourteen, while still reporting version 3.0.0. On that build our old
"list storage drives" code (0x1013) is SYSTEM_SLEEP and sets the inactivity
sleep to one minute; our old "load scope settings" code (0x1009) is a MEMS
save. These tests pin how the client finds out (the per-block code counts in
the version string) and what it then refuses to send.
"""

import struct
import unittest

from py2flamingo.core import server_layout as sl
from py2flamingo.core.metadata_document import legacy_scope_settings_text, parse
from py2flamingo.core.tcp_protocol import ProtocolEncoder

POST_1006 = (
    "ControlSystem - Oct  6 2026 - 14:03:00 - 3.0.0 - 20.10.58.7.2.20.19.9.8.8.7.4"
)
POST_1113 = (
    "ControlSystem - Nov 13 2026 - 10:00:00 - 3.0.0 - 21.10.62.7.2.20.19.9.8.8.7.4"
)
SERVER_300 = (
    "ControlSystem - Sep 19 2026 - 09:00:00 - 3.0.0 - 26.10.58.7.2.20.19.9.8.8.7.5"
)


class LayoutTestCase(unittest.TestCase):
    def tearDown(self):
        sl.clear_active()


class TestReadingTheVersion(LayoutTestCase):
    def test_both_known_builds_are_told_apart_though_both_say_3_0_0(self):
        old = sl.layout_for(sl.parse_server_version(SERVER_300))
        new = sl.layout_for(sl.parse_server_version(POST_1006))
        self.assertIs(old, sl.REFERENCE)
        self.assertIs(new, sl.LAYOUT_2026_10_06)

    def test_a_date_with_two_spaces_survives_the_split(self):
        v = sl.parse_server_version(POST_1006)
        self.assertEqual(v.build_date, "Oct  6 2026")
        self.assertEqual(v.system_version, "3.0.0")

    def test_garbage_is_not_a_version(self):
        self.assertIsNone(sl.parse_server_version(""))
        self.assertIsNone(
            sl.parse_server_version("ControlSystem - x - y - 3.0.0 - 1.2")
        )

    def test_our_string_parses_the_way_the_server_splits_it(self):
        """The server splits on '-' into five fields; a '-' inside a field
        (a version like 0.6.2-dev) would shift every field after it."""
        mine = sl.client_version_string("0.6.2-dev")
        self.assertEqual(len(mine.split("-")), 5)
        self.assertEqual(sl.parse_server_version(mine).counts, sl.REFERENCE.counts)


class TestTheTablesMatchTheirCounts(LayoutTestCase):
    """Each table must hold exactly the codes its counts say exist."""

    def test_common_codes_are_contiguous_and_end_where_the_count_says(self):
        for layout in sl.KNOWN_LAYOUTS.values():
            common = sorted(
                v for k, v in layout.codes.items() if k.startswith("COMMON_")
            )
            n = layout.counts[sl.BLOCK_ORDER.index("COMMON")]
            self.assertEqual(common, list(range(0x1001, 0x1000 + n)), layout.name)

    def test_metadata_codes_are_contiguous(self):
        for layout in sl.KNOWN_LAYOUTS.values():
            meta = sorted(
                v for k, v in layout.codes.items() if k.startswith("META_DATA_")
            )
            n = layout.counts[sl.BLOCK_ORDER.index("META_DATA")]
            self.assertEqual(meta, list(range(0xC001, 0xC000 + n)), layout.name)

    def test_only_common_and_metadata_moved_on_2026_10_06(self):
        self.assertEqual(sl.LAYOUT_2026_10_06.changed_blocks, {"COMMON", "META_DATA"})


class TestTheGuard(LayoutTestCase):
    def setUp(self):
        sl.set_active(sl.LAYOUT_2026_10_06)

    def test_stale_constants_that_mean_something_else_now_are_refused(self):
        # 0x1013 STORAGE_PATH_SET -> SYSTEM_SLEEP; 0x1009 SCOPE_SETTINGS_LOAD ->
        # MEMS_SPEC_SETTINGS_SAVE; 0x1008 SCOPE_SETTINGS_SAVE -> MEMS_CAL_SETTINGS_LOAD
        for code in (0x1013, 0x1009, 0x1008, 0x1007, 0x1014, 0x1015):
            with self.assertRaises(sl.CommandUnavailable, msg=hex(code)):
                sl.check_sendable(code)

    def test_codes_that_mean_the_same_or_were_looked_up_pass(self):
        for code in (0x1001, 0x1002, 0x1006, sl.code("COMMON_STORAGE_PATH_SET")):
            sl.check_sendable(code)

    def test_document_commands_that_write_on_the_server_are_not_sendable(self):
        for name in ("META_DATA_DOCUMENT_LOAD", "META_DATA_DOCUMENT_SAVE"):
            with self.assertRaises(sl.CommandUnavailable):
                sl.check_sendable(sl.LAYOUT_2026_10_06.codes[name])

    def test_blocks_that_did_not_move_are_untouched(self):
        for code in (0x6003, 0x6005, 0x3004, 0x2001, 0xA007):
            sl.check_sendable(code)

    def test_the_encoder_refuses(self):
        with self.assertRaises(sl.CommandUnavailable):
            ProtocolEncoder().encode_command(code=0x1013)

    def test_the_lookup_gives_the_new_number(self):
        self.assertEqual(sl.code("COMMON_STORAGE_PATH_SET", fallback=0x1013), 0x100D)
        with self.assertRaises(sl.CommandUnavailable):
            sl.code("COMMON_SCOPE_SETTINGS_LOAD")

    def test_no_server_identified_means_no_check_and_the_3_0_0_numbers(self):
        sl.clear_active()
        sl.check_sendable(0x1013)
        self.assertEqual(sl.code("COMMON_STORAGE_PATH_SET", fallback=0x1013), 0x1013)

    def test_the_3_0_0_layout_refuses_nothing(self):
        sl.set_active(sl.REFERENCE)
        for code in (0x1013, 0x1009, 0x1008):
            sl.check_sendable(code)


class TestABuildThisClientDoesNotKnow(LayoutTestCase):
    """The next build: refuse what moved, keep what matches a known build."""

    def setUp(self):
        # One more CAMERA command than any known build; COMMON as 2026-10-06.
        version = sl.parse_server_version(
            "ControlSystem - Jan  1 2027 - 08:00:00 - 3.0.0 - "
            "20.10.59.7.2.20.19.9.8.8.7.4"
        )
        self.layout = sl.layout_for(version)
        sl.set_active(self.layout)

    def test_it_is_not_recognized_and_names_the_block(self):
        self.assertFalse(self.layout.recognized)
        self.assertEqual(self.layout.unknown_blocks, {"CAMERA"})
        self.assertIn("CAMERA", self.layout.describe())

    def test_every_camera_command_is_refused(self):
        with self.assertRaises(sl.CommandUnavailable) as caught:
            sl.check_sendable(0x3004)  # WORKFLOW_START in every known build
        self.assertIn("update", str(caught.exception))

    def test_blocks_matching_a_known_build_keep_working(self):
        self.assertEqual(sl.code("COMMON_STORAGE_PATH_SET"), 0x100D)
        self.assertTrue(self.layout.has_metadata_document)
        sl.check_sendable(0x6003)

    def test_the_override_lets_a_code_through(self):
        import os

        os.environ[sl.OVERRIDE_ENV] = "1"
        try:
            sl.check_sendable(0x3004)
        finally:
            del os.environ[sl.OVERRIDE_ENV]


POST_1201 = (
    "ControlSystem - Dec  1 2026 - 07:41:06 - 3.0.0 - " "22.10.62.7.2.20.19.9.8.8.7.4"
)


class TestThe2026_12_01Build(LayoutTestCase):
    """SYSTEM_CLOCK appended to COMMON at 0x1015; nothing else moved."""

    def setUp(self):
        self.layout = sl.layout_for(sl.parse_server_version(POST_1201))
        sl.set_active(self.layout)

    def test_it_is_recognized(self):
        self.assertIs(self.layout, sl.LAYOUT_2026_12_01)
        self.assertTrue(self.layout.recognized)
        self.assertTrue(self.layout.has_metadata_document)

    def test_common_codes_are_those_of_the_11_13_build(self):
        for name, value in sl.LAYOUT_2026_11_13.codes.items():
            self.assertEqual(self.layout.code(name), value, name)

    def test_the_clock_command(self):
        self.assertEqual(sl.code("COMMON_SYSTEM_CLOCK"), 0x1015)
        sl.check_sendable(0x1015)
        with self.assertRaises(sl.CommandUnavailable):
            sl.LAYOUT_2026_11_13.code("COMMON_SYSTEM_CLOCK")

    def test_storage_path_and_binning_go_out(self):
        for code in (0x100F, 0x1010, 0x1011, 0x303C, 0x303D, 0x3027):
            sl.check_sendable(code)

    def test_a_stale_3_0_0_common_code_is_still_refused(self):
        with self.assertRaises(sl.CommandUnavailable):
            sl.check_sendable(0x1016)


class TestThe2026_11_13Build(LayoutTestCase):
    """COMMON renumbered again; CAMERA grew at its end only (binning)."""

    def setUp(self):
        self.layout = sl.layout_for(sl.parse_server_version(POST_1113))
        sl.set_active(self.layout)

    def test_it_is_recognized(self):
        self.assertIs(self.layout, sl.LAYOUT_2026_11_13)
        self.assertTrue(self.layout.has_metadata_document)

    def test_camera_commands_still_go_out(self):
        # Without appended_blocks the count change (58 -> 62) would refuse these.
        for code in (0x3004, 0x3006, 0x3007, 0x3009, 0x3027, 0x302B, 0x3033, 0x3039):
            sl.check_sendable(code)

    def test_the_new_binning_codes_are_looked_up_by_name(self):
        self.assertEqual(sl.code("CAMERA_BINNING_GET"), 0x303D)
        sl.check_sendable(0x303D)

    def test_a_code_past_the_old_camera_end_is_not_assumed(self):
        # 0x3042 is a client constant no server header defines.
        with self.assertRaises(sl.CommandUnavailable):
            sl.check_sendable(0x3042)

    def test_storage_paths_moved_again_and_stale_numbers_are_refused(self):
        self.assertEqual(sl.code("COMMON_STORAGE_PATH_SET", fallback=0x1013), 0x100F)
        self.assertEqual(sl.code("COMMON_STORAGE_PATH_TEST"), 0x1011)
        # 10-06's STORAGE_PATH_SET is COMM_SUPPORT_EXE_CMD here; 3.0.0's is SLEEP.
        for code in (0x100D, 0x1013, 0x1008, 0x1009, 0x1014):
            with self.assertRaises(sl.CommandUnavailable, msg=hex(code)):
                sl.check_sendable(code)

    def test_a_later_build_with_the_same_camera_count_inherits_the_append(self):
        later = sl.layout_for(
            sl.parse_server_version(
                "ControlSystem - Jan  1 2027 - 08:00:00 - 3.0.0 - "
                "23.10.62.7.2.20.19.9.8.8.7.4"
            )
        )
        self.assertFalse(later.recognized)
        self.assertIn("CAMERA", later.appended_blocks)
        later.check_sendable(0x3004)
        self.assertEqual(later.unknown_blocks, {"COMMON"})


class TestTheSettingsDocument(unittest.TestCase):
    DOC = (
        "<MetaData>\n  <Instrument>\n    <Microscope characteristics>\n"
        "      Name = n7\n      Type = T, X, L, V SPIM\n"
        "      <Address>\n        IP = 10.0.0.1\n        Port = 53717\n      </Address>\n"
        "    </Microscope characteristics>\n"
        "    <Electronic box hardware>\n      <Stage motors and controllers>\n"
        "        <Stage z>\n          Soft limit max = 25.000\n          Home =\n"
        "        </Stage z>\n"
        "      </Stage motors and controllers>\n    </Electronic box hardware>\n"
        "    <Microscope Hardware>\n      <Detection>\n        <Detection 1>\n"
        "          Tube lens focal length (mm) = 200\n"
        "          <Detection lens>\n            Magnification = 6.205\n"
        "          </Detection lens>\n        </Detection 1>\n"
        "      </Detection>\n    </Microscope Hardware>\n  </Instrument>\n</MetaData>\n"
    )

    def _sections(self):
        import tempfile
        from pathlib import Path

        from py2flamingo.utils.file_handlers import text_to_dict

        text, missing = legacy_scope_settings_text(parse(self.DOC))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ScopeSettings.txt"
            path.write_text(text)
            return text_to_dict(path), missing

    def test_the_keys_the_client_reads_come_out_in_the_old_layout(self):
        sections, _ = self._sections()
        self.assertEqual(sections["Stage limits"]["Soft limit max z-axis"], "25.000")
        self.assertEqual(sections["Type"]["Objective lens magnification"], "6.205")
        self.assertEqual(sections["Type"]["Tube lens design focal length (mm)"], "200")
        self.assertEqual(sections["Type"]["Microscope name"], "n7")
        self.assertEqual(sections["Type"]["Microscope address"], "10.0.0.1 53717")

    def test_an_empty_value_is_left_out_not_written_as_blank(self):
        """float("") would fail every reader; a missing key falls back."""
        sections, missing = self._sections()
        self.assertNotIn("Home z-axis", sections["Stage limits"])
        self.assertIn("Stage limits/Home z-axis", missing)

    def test_the_config_loader_finds_the_microscope_name(self):
        import tempfile
        from pathlib import Path

        from py2flamingo.configs.config_loader import (
            _read_scope_microscope_name,
            _read_scope_optics,
        )

        text, _ = legacy_scope_settings_text(parse(self.DOC))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ScopeSettings.txt"
            path.write_text(text)
            self.assertEqual(_read_scope_microscope_name(path), "n7")
            self.assertEqual(_read_scope_optics(path)["objective_magnification"], 6.205)


class TestAgainstTheSyntheticScope(LayoutTestCase):
    """Over a real socket: identify, fetch settings, list drives."""

    def _connect(self, layout):
        import os
        import tempfile

        from py2flamingo.core.tcp_connection import TCPConnection
        from py2flamingo.models.connection import ConnectionConfig
        from py2flamingo.services.connection_service import MVCConnectionService
        from py2flamingo.testing.synthetic_microscope import SyntheticMicroscope

        scope = SyntheticMicroscope(command_port=0, live_port=0, layout=layout)
        scope.start()
        self.addCleanup(scope.stop)
        service = MVCConnectionService(TCPConnection(), ProtocolEncoder())
        # get_microscope_settings writes microscope_settings/ in the cwd.
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)
        service.connect(
            ConnectionConfig("127.0.0.1", scope.command_port, scope.live_port)
        )
        self.addCleanup(lambda: service.is_connected() and service.disconnect())
        return scope, service

    def test_a_2026_10_06_server_is_identified_and_read_from_its_document(self):
        from pathlib import Path

        scope, service = self._connect(sl.LAYOUT_2026_10_06)
        self.assertIs(sl.active(), sl.LAYOUT_2026_10_06)
        sent = scope.received(0x1002)[0]
        self.assertTrue(sent.additional_data.startswith(b"Flamingo_Control - "))

        settings = service.get_microscope_settings()
        self.assertEqual(settings["Type"]["Microscope name"], "synthetic")
        self.assertEqual(settings["Stage limits"]["Soft limit max x-axis"], "12.310")
        self.assertTrue(Path("microscope_settings/SystemMetaData.txt").exists())
        # Read with the read-only request, never the reload-and-save one.
        self.assertTrue(scope.received(0x1001))
        self.assertFalse(scope.received(0xC003))

        self.assertEqual(service.query_available_drives(), ["/media/synthetic/drive1"])
        self.assertTrue(scope.received(0x100D))
        self.assertIsNone(scope.sleep_minutes, "0x1013 would have set the sleep timer")

    def test_a_2026_11_13_server_is_identified_and_its_camera_still_answers(self):
        scope, service = self._connect(sl.LAYOUT_2026_11_13)
        self.assertIs(sl.active(), sl.LAYOUT_2026_11_13)
        settings = service.get_microscope_settings()
        self.assertEqual(settings["Type"]["Microscope name"], "synthetic")
        self.assertEqual(service.query_available_drives(), ["/media/synthetic/drive1"])
        self.assertTrue(scope.received(0x100F))
        self.assertIsNone(scope.sleep_minutes)
        # A camera command passes the guard and reaches the scope.
        from py2flamingo.services.camera_service import CameraService

        width, height = CameraService(service).get_image_size()
        self.assertGreater(width, 0)
        self.assertTrue(scope.received(0x3027))

    def test_a_board_notice_is_logged_as_a_warning(self):
        from types import SimpleNamespace

        scope, service = self._connect(sl.LAYOUT_2026_11_13)
        message = SimpleNamespace(
            subsystem_id=7,
            hardware_id=0,
            additional_data=b"4\n12\nScope_Board\x00",
        )
        with self.assertLogs(service.logger, level="WARNING") as logs:
            service._on_device_notice("COMMON_DEVICE_LOST", message)
        self.assertIn("board lost", logs.output[0])
        self.assertIn("Scope_Board", logs.output[0])
        self.assertEqual(service.device_notices[-1][1], "COMMON_DEVICE_LOST")

    def test_a_3_0_0_server_is_read_exactly_as_before(self):
        scope, service = self._connect(sl.REFERENCE)
        self.assertIs(sl.active(), sl.REFERENCE)
        settings = service.get_microscope_settings()
        self.assertEqual(settings["Type"]["Microscope name"], "synthetic")
        self.assertTrue(scope.received(0x1009))
        self.assertEqual(service.query_available_drives(), ["/media/synthetic/drive1"])
        self.assertTrue(scope.received(0x1013))

    def test_disconnecting_forgets_the_layout(self):
        _, service = self._connect(sl.LAYOUT_2026_10_06)
        service.disconnect()
        self.assertIsNone(sl.active())

    def test_frames_after_the_reply_are_left_for_the_reader(self):
        """The handshake reader stops at its reply; the next exchange still
        finds its own reply rather than a leftover frame."""
        scope, service = self._connect(sl.LAYOUT_2026_10_06)
        service.get_microscope_settings()  # leaves a STATE_GET frame behind
        header, _ = service._exchange_frames(0x1002, want=0x1002, additional=b"x")
        self.assertEqual(struct.unpack_from("<I", header, 4)[0], 0x1002)


if __name__ == "__main__":
    unittest.main()
