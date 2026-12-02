"""At every connect the app says whether the server is the build it expects.

The server's version number stays 3.0.0 across builds that renumber its
commands, so the verdict comes from the code counts in its version string
(core/server_layout). It is computed in the connection service at connect and
shown on the Connection tab; a build the app does not know also raises a
warning window.
"""

from __future__ import annotations

import unittest

from py2flamingo.core import server_layout as sl
from tests.synthetic_scope_case import SyntheticScopeCase


def verdict_for(counts: str):
    version = sl.parse_server_version(
        f"ControlSystem - Dec  1 2026 - 07:41:06 - 3.0.0 - {counts}"
    )
    return sl.build_verdict(version, sl.layout_for(version))


class TestTheVerdict(unittest.TestCase):
    def test_the_newest_known_build_is_expected(self):
        v = verdict_for(sl.NEWEST.counts_text)
        self.assertEqual(v.level, "expected")
        self.assertIn(sl.NEWEST.name, v.headline)

    def test_an_older_known_build_is_named_as_older(self):
        v = verdict_for(sl.LAYOUT_2026_11_13.counts_text)
        self.assertEqual(v.level, "older")
        self.assertIn(sl.LAYOUT_2026_11_13.name, v.headline)
        self.assertIn(sl.NEWEST.name, v.detail)

    def test_an_unknown_build_names_what_is_refused_and_what_to_do(self):
        v = verdict_for("23.10.62.7.2.20.19.9.8.8.7.4")
        self.assertEqual(v.level, "unknown")
        self.assertIn("COMMON", v.detail)
        self.assertIn("23.10.62.7.2.20.19.9.8.8.7.4", v.detail)
        self.assertIn("check_server_updates.sh", v.detail)

    def test_a_version_that_could_not_be_read_is_its_own_verdict(self):
        v = sl.build_verdict(None, None)
        self.assertEqual(v.level, "unread")


class TestAtConnect(SyntheticScopeCase):
    counts = sl.NEWEST.counts

    def configure_scope(self, scope) -> None:
        import dataclasses

        scope.layout = dataclasses.replace(sl.NEWEST, counts=self.counts)

    def setUp(self):
        super().setUp()
        self.addCleanup(sl.clear_active)

    def test_the_connection_carries_the_verdict(self):
        self.assertEqual(self.connection.server_build_verdict.level, "expected")


class TestAtConnectToAnUnknownBuild(TestAtConnect):
    counts = (23, 10, 62, 7, 2, 20, 19, 9, 8, 8, 7, 4)

    def test_the_connection_carries_the_verdict(self):
        self.assertEqual(self.connection.server_build_verdict.level, "unknown")


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# The Connection tab
# ---------------------------------------------------------------------------


class _Controller:
    """A controller whose service carries a verdict, as after a connect."""

    def __init__(self, counts: str):
        from types import SimpleNamespace

        self._service = SimpleNamespace(server_build_verdict=verdict_for(counts))

    def get_connection_status(self):
        return {"connected": True}


_qapp = None


def _view(counts: str):
    from PyQt5.QtWidgets import QApplication

    from py2flamingo.views.connection_view import ConnectionView

    global _qapp  # keep it alive: a collected QApplication takes Qt down
    _qapp = QApplication.instance() or QApplication([])
    return ConnectionView(_Controller(counts))


def test_an_unknown_build_opens_a_warning_and_marks_the_readout():
    view = _view("23.10.62.7.2.20.19.9.8.8.7.4")
    try:
        view._report_server_build()
        box = view._server_build_box
        assert box.isVisible() and not box.isModal()
        assert "NOT RECOGNIZED" in box.text()
        assert "NOT RECOGNIZED" in view.message_label.text()
        assert view._server_build_lines()[0].startswith("!! Server build")
        box.close()
    finally:
        view.deleteLater()


def test_the_expected_build_opens_nothing_and_is_named_in_the_readout():
    view = _view(sl.NEWEST.counts_text)
    try:
        view._report_server_build()
        assert not hasattr(view, "_server_build_box")
        assert "the build this app expects" in view._server_build_lines()[0]
    finally:
        view.deleteLater()
