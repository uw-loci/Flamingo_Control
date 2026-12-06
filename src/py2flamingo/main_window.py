"""
Main Window - View Composition and UI Layout

This module provides the MainWindow class that composes all UI views
into a cohesive application window. The MainWindow is responsible for:
- Creating the main application window layout
- Composing ConnectionView and WorkflowView into tabs
- Creating menu bar with File and Help menus
- Creating status bar
- Handling window lifecycle events
"""

import logging
from typing import Optional

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QCloseEvent, QIcon, QShowEvent
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QTabBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from py2flamingo.resources import get_app_icon
from py2flamingo.services.window_geometry_manager import WindowGeometryManager
from py2flamingo.views import (
    ConnectionView,
    ImageControlsWindow,
    SampleInfoView,
    StageControlView,
    WorkflowView,
)
from py2flamingo.views.camera_live_viewer import CameraLiveViewer


class MainWindow(QMainWindow):
    """Main application window that composes all views.

    This class creates the main window UI by composing views created
    in the Views layer. It uses a tab widget to organize the
    ConnectionView, WorkflowView, SampleInfoView, and StageControlView into separate tabs.

    The window includes:
    - Menu bar (File → Exit, View → Camera/Image Controls, Help → About)
    - Tab widget with Connection, Workflow, Sample Info, and Stage Control tabs
    - Scroll areas for each tab to handle content overflow
    - Status bar for application messages
    - Intelligent auto-sizing based on screen dimensions (90% of screen height)
    - Access to independent windows: Camera Live Viewer and Image Controls
    - Benchmark 3D Viewer action in Tools menu

    Example:
        main_window = MainWindow(connection_view, workflow_view, sample_info_view,
                                 stage_control_view=stage_view,
                                 camera_live_viewer=camera_viewer,
                                 image_controls_window=image_controls)
        main_window.setWindowTitle("Flamingo Microscope Control")
        # Window automatically sizes to 90% of screen height and centers itself
        main_window.show()
    """

    def __init__(
        self,
        connection_view: ConnectionView,
        workflow_view: WorkflowView,
        sample_info_view: Optional[SampleInfoView] = None,
        status_indicator_widget=None,
        stage_control_view=None,
        camera_live_viewer=None,
        image_controls_window=None,
        app=None,
        geometry_manager: Optional[WindowGeometryManager] = None,
    ):
        """Initialize main window with view components.

        Args:
            connection_view: ConnectionView instance for connection management
            workflow_view: WorkflowView instance for workflow operations
            sample_info_view: Optional SampleInfoView instance for sample configuration
            status_indicator_widget: Optional status indicator widget
            stage_control_view: Optional StageControlView instance
            camera_live_viewer: Optional CameraLiveViewer instance
            image_controls_window: Optional ImageControlsWindow instance
            app: Optional FlamingoApplication instance for accessing app-level resources
            geometry_manager: Optional WindowGeometryManager for saving/restoring geometry
        """
        super().__init__()

        self.app = (
            app  # Reference to FlamingoApplication for accessing sample_view etc.
        )
        self._geometry_manager = geometry_manager
        self._geometry_restored = False
        self.connection_view = connection_view
        self.workflow_view = workflow_view
        self.sample_info_view = sample_info_view
        self.status_indicator_widget = status_indicator_widget
        self.stage_control_view = stage_control_view
        self.camera_live_viewer = camera_live_viewer
        self.image_controls_window = image_controls_window

        # panel_id -> the scroll area holding that tool's tab. Populated on
        # demand; a tool that is never opened never gets a tab.
        self._panel_tabs: dict = {}
        self._panels_menu = None

        self._setup_ui()
        self._setup_menu()
        self.setWindowIcon(get_app_icon())  # Use flamingo icon

    def _setup_ui(self):
        """Create and layout all UI components.

        This method creates:
        - Central widget with vertical layout
        - Tab widget with Connection, Workflow, Sample Info, and Live Feed tabs
        - Scroll areas for each tab to handle content overflow
        - Status bar
        """
        # Create central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        # Create layout
        layout = QVBoxLayout()
        central_widget.setLayout(layout)

        # Create tab widget
        self.tabs = QTabWidget()

        # Add views as tabs with scroll areas
        self.tabs.addTab(self._wrap_in_scroll_area(self.connection_view), "Connection")
        self.tabs.addTab(self._wrap_in_scroll_area(self.workflow_view), "Workflow")

        # Add sample info tab if available
        if self.sample_info_view is not None:
            self.tabs.addTab(
                self._wrap_in_scroll_area(self.sample_info_view), "Sample Info"
            )

        # Add stage control tab (enhanced view only)
        if self.stage_control_view is not None:
            self.tabs.addTab(
                self._wrap_in_scroll_area(self.stage_control_view), "Stage Control"
            )

        # Add tabs to layout
        layout.addWidget(self.tabs)

        # Connect tab change signal for logging
        self.tabs.currentChanged.connect(self._on_tab_changed)

        # Create status bar with status indicator
        status_bar = self.statusBar()

        # Add status indicator widget to status bar if provided
        if self.status_indicator_widget is not None:
            # Add to left side of status bar (permanent widget)
            status_bar.addPermanentWidget(self.status_indicator_widget)

        status_bar.showMessage("Ready")

        # Set intelligent default window size based on screen dimensions
        self._set_default_size()

    # ------------------------------------------------------------------
    # Tool panels
    # ------------------------------------------------------------------
    # Tools that used to open as separate windows join the EXISTING tab bar
    # instead. Tabs already own the full window area, so a tool gets the whole
    # width rather than competing with Connection/Workflow/Stage Control for
    # it, and nothing can end up on top of anything else.
    #
    # This replaced a QDockWidget arrangement that failed on both counts: a
    # docked panel squeezed the other tabs into an unusable sliver, and the
    # floating Sample View — a Qt.Tool window, which by design sits above its
    # parent — then covered the docked panel anyway.
    #
    # Sample View is NOT among these. Moving napari's vispy canvas to any new
    # parent raises GL_INVALID_VALUE on the next paint and closes the
    # application, so it stays an independent top-level window.
    def add_panel_tab(self, panel_id: str, title: str, widget: QWidget) -> int:
        """Show a tool as a tab, or switch to the tab it already has.

        Returns the tab index. Panel tabs carry a close button; the built-in
        tabs do not, because closing Connection or Workflow is not a thing
        anyone means to do.
        """
        existing = self._panel_tabs.get(panel_id)
        if existing is not None:
            index = self.tabs.indexOf(existing)
            if index >= 0:
                self.tabs.setCurrentIndex(index)
                return index
            # The tab was closed; fall through and add it again.
            self._panel_tabs.pop(panel_id, None)

        container = self._wrap_in_scroll_area(widget)
        index = self.tabs.addTab(container, title)
        self._panel_tabs[panel_id] = container

        close = QToolButton(self.tabs)
        close.setText("\u00d7")
        close.setAutoRaise(True)
        close.setToolTip(f"Close {title}")
        close.clicked.connect(
            lambda _checked=False, pid=panel_id: self.close_panel_tab(pid)
        )
        self.tabs.tabBar().setTabButton(index, QTabBar.RightSide, close)

        self.tabs.setCurrentIndex(index)
        self._refresh_panels_menu()
        return index

    def close_panel_tab(self, panel_id: str) -> bool:
        """Remove a tool's tab. The tool itself is kept, not destroyed.

        Reopening it from the menu should come back to the state it was left
        in — a half-filled bounding box is worth more than a fresh dialog.
        """
        container = self._panel_tabs.pop(panel_id, None)
        if container is None:
            return False
        index = self.tabs.indexOf(container)
        if index >= 0:
            self.tabs.removeTab(index)
        # Detach the tool from the scroll area so reopening can re-wrap it.
        inner = container.takeWidget() if hasattr(container, "takeWidget") else None
        if inner is not None:
            inner.setParent(None)
        container.deleteLater()
        self._refresh_panels_menu()
        return True

    def _show_as_panel(self, panel_id: str, title: str, widget: QWidget) -> None:
        """Show a tool as a tab, or as its own window if that fails.

        Everything reached from the Extensions menu is a QDialog that has
        always opened as an independent window, so falling back to that loses
        nothing. A layout convenience must never be the reason a tool will not
        open.
        """
        try:
            self.add_panel_tab(panel_id, title, widget)
            return
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "Could not tab %s (%r); showing as a window", panel_id, exc
            )
        widget.show()
        widget.raise_()
        widget.activateWindow()

    def _refresh_panels_menu(self) -> None:
        """Rebuild the Panels submenu to match the tools currently tabbed."""
        menu = getattr(self, "_panels_menu", None)
        if menu is None:
            return
        menu.clear()
        if not self._panel_tabs:
            placeholder = QAction("(no tools open)", self)
            placeholder.setEnabled(False)
            menu.addAction(placeholder)
            return
        for panel_id, container in sorted(self._panel_tabs.items()):
            index = self.tabs.indexOf(container)
            if index < 0:
                continue
            title = self.tabs.tabText(index)
            act = QAction(f"Go to {title}", self)
            act.setStatusTip(f"Switch to the {title} tab")
            act.triggered.connect(
                lambda _checked=False, pid=panel_id: self.add_panel_tab_focus(pid)
            )
            menu.addAction(act)

    def add_panel_tab_focus(self, panel_id: str) -> bool:
        """Switch to an already-open tool's tab."""
        container = self._panel_tabs.get(panel_id)
        if container is None:
            return False
        index = self.tabs.indexOf(container)
        if index < 0:
            return False
        self.tabs.setCurrentIndex(index)
        return True

    def _wrap_in_scroll_area(self, widget: QWidget) -> QScrollArea:
        """Wrap a widget in a scroll area for overflow handling.

        Args:
            widget: Widget to wrap in scroll area

        Returns:
            QScrollArea containing the widget
        """
        scroll_area = QScrollArea()
        scroll_area.setWidget(widget)
        scroll_area.setWidgetResizable(True)  # Allow widget to resize with scroll area
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        return scroll_area

    def _set_default_size(self):
        """Set default window size based on available screen space.

        Sets window to approximately 90% of screen height and a reasonable width,
        ensuring the interface is visible without extending beyond screen boundaries.
        """
        # Get available screen geometry (excluding taskbar/dock)
        screen = QApplication.primaryScreen()
        if screen:
            available_geometry = screen.availableGeometry()
            screen_width = available_geometry.width()
            screen_height = available_geometry.height()

            # Set window to 90% of screen height and compact width
            target_width = min(
                600, int(screen_width * 0.4)
            )  # Max 600px or 40% width (compact UI)
            target_height = int(screen_height * 0.9)  # 90% of screen height

            self.resize(target_width, target_height)

            # Center the window on screen
            x = (screen_width - target_width) // 2
            y = (screen_height - target_height) // 2
            self.move(x, y)

    def _setup_menu(self):
        """Create menu bar with File, View, Tools, Extensions, and Help menus.

        Creates:
        - File menu with Exit action
        - View menu with Image Controls action
        - Tools menu with debug/test functions (requires connection)
        - Extensions menu with advanced features (requires connection + Sample View)
        - Help menu with About action
        """
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("&File")

        exit_action = QAction("E&xit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.setStatusTip("Exit application")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # Edit menu
        edit_menu = menubar.addMenu("&Edit")

        settings_action = QAction("&Settings...", self)
        settings_action.setShortcut("Ctrl+,")
        settings_action.setStatusTip("Open application settings")
        settings_action.triggered.connect(self._on_settings)
        edit_menu.addAction(settings_action)

        edit_menu.addSeparator()

        # Always enabled: the dialog handles a disconnected scope by letting you
        # finish and record the hardware-dependent parts later. Gating it on a
        # connection would hide the one screen that explains why an unconfigured
        # microscope is running on placeholder stage limits.
        self.microscope_setup_action = QAction("&Microscope Setup...", self)
        self.microscope_setup_action.setStatusTip(
            "Set stage limits and the safe reference position for this microscope"
        )
        self.microscope_setup_action.triggered.connect(self._on_microscope_setup)
        edit_menu.addAction(self.microscope_setup_action)

        self.go_to_reference_action = QAction("Go to &Reference Position", self)
        self.go_to_reference_action.setStatusTip(
            "Send the stage to the configured safe recovery position"
        )
        self.go_to_reference_action.triggered.connect(self._on_go_to_reference)
        edit_menu.addAction(self.go_to_reference_action)

        # View menu
        view_menu = menubar.addMenu("&View")

        # Camera Live Viewer action
        if self.camera_live_viewer is not None:
            camera_viewer_action = QAction("&Camera Live Viewer...", self)
            camera_viewer_action.setShortcut("Ctrl+L")
            camera_viewer_action.setStatusTip("Open Camera Live Viewer window")
            camera_viewer_action.triggered.connect(self._show_camera_viewer)
            view_menu.addAction(camera_viewer_action)

        # Image Controls action
        if self.image_controls_window is not None:
            image_controls_action = QAction("&Image Controls...", self)
            image_controls_action.setShortcut("Ctrl+I")
            image_controls_action.setStatusTip("Open Image Controls window")
            image_controls_action.triggered.connect(self._show_image_controls)
            view_menu.addAction(image_controls_action)

        # Stage Jog Panel action (non-modal, always-on-top; works disconnected)
        jog_panel_action = QAction("Stage &Jog Panel...", self)
        jog_panel_action.setShortcut("Ctrl+J")
        jog_panel_action.setStatusTip(
            "Open the stage jog panel (W/A/S/D = XY, Q/E = Z while it is open)"
        )
        jog_panel_action.triggered.connect(self._show_jog_panel)
        view_menu.addAction(jog_panel_action)

        # Panels submenu — one toggle per dockable panel, plus the reset that
        # rescues a layout restored from an older build or a detached monitor.
        view_menu.addSeparator()
        self._panels_menu = view_menu.addMenu("&Panels")
        self._refresh_panels_menu()

        # Tools menu (requires connection)
        tools_menu = menubar.addMenu("&Tools")

        # The 3D Voxel Test and Volume Scan items ran scripts from the tests/
        # package, which is not shipped with the app and replaced the crash
        # handler (sys.excepthook) when imported. The scan moved the stage
        # over a fixed, hard-coded volume without the acquisition lock. They
        # stay listed, always disabled, so the menu explains where they went.
        tools_menu.setToolTipsVisible(True)
        unavailable = (
            "Not available: this test ran a development script that is not part "
            "of the application, and it moved the stage without the acquisition "
            "lock."
        )
        self.voxel_test_action = QAction("3D &Voxel Test", self)
        self.voxel_test_action.setToolTip(unavailable)
        self.voxel_test_action.setStatusTip(unavailable)
        self.voxel_test_action.setEnabled(False)
        tools_menu.addAction(self.voxel_test_action)

        self.volume_scan_action = QAction("&Volume Scan", self)
        self.volume_scan_action.setToolTip(unavailable)
        self.volume_scan_action.setStatusTip(unavailable)
        self.volume_scan_action.setEnabled(False)
        tools_menu.addAction(self.volume_scan_action)

        self.calibrate_action = QAction("&Calibrate Objective...", self)
        self.calibrate_action.setStatusTip("Calibrate objective center position")
        self.calibrate_action.triggered.connect(self._on_calibrate_objective)
        self.calibrate_action.setEnabled(False)
        tools_menu.addAction(self.calibrate_action)

        tools_menu.addSeparator()
        self.benchmark_action = QAction("&Benchmark 3D Viewer...", self)
        self.benchmark_action.setStatusTip(
            "Run performance benchmarks on 3D transforms"
        )
        self.benchmark_action.triggered.connect(self._on_benchmark_3d)
        self.benchmark_action.setEnabled(False)
        tools_menu.addAction(self.benchmark_action)

        tools_menu.addSeparator()

        # Connection Tests submenu
        self.conn_tests_menu = tools_menu.addMenu("Connection &Tests")
        self.conn_tests_menu.setEnabled(False)

        self._debug_commands = [
            ("SYSTEM_STATE_GET", 40967, "SYSTEM_STATE_GET"),
            ("CAMERA_FOV_GET", 12343, "CAMERA_PIXEL_FIELD_OF_VIEW_GET"),
            ("CAMERA_SIZE_GET", 12327, "CAMERA_IMAGE_SIZE_GET"),
            ("STAGE_POS_GET", 24584, "STAGE_POSITION_GET"),
        ]
        for label, code, name in self._debug_commands:
            action = QAction(f"Query {label}...", self)
            action.setStatusTip(f"Send {name} command and display raw response")
            action.triggered.connect(
                lambda checked, c=code, n=name: self._on_debug_query(c, n)
            )
            self.conn_tests_menu.addAction(action)

        self.conn_tests_menu.addSeparator()

        self.save_settings_action = QAction("&Save Settings to Microscope...", self)
        self.save_settings_action.setStatusTip(
            "Send current settings file back to microscope (tests SCOPE_SETTINGS_SAVE)"
        )
        self.save_settings_action.triggered.connect(self._on_save_settings)
        self.conn_tests_menu.addAction(self.save_settings_action)

        self.set_clock_action = QAction("Set Server &Clock from This Computer...", self)
        self.set_clock_action.setStatusTip(
            "Compare the microscope computer's clock with this one and set it "
            "(server builds from 2026-11-24)"
        )
        self.set_clock_action.triggered.connect(self._on_set_server_clock)
        self.conn_tests_menu.addAction(self.set_clock_action)

        self.conn_tests_menu.addSeparator()
        # One entry per functional area, each runnable on its own (its
        # prerequisites come along), and "All checks" for the combined run.
        from py2flamingo.verification.model import AREAS

        verification_menu = self.conn_tests_menu.addMenu("Post-update &verification")
        self.verification_action = QAction("&All checks...", self)
        self.verification_action.setStatusTip(
            "Check every command this app uses against the connected microscope"
        )
        self.verification_action.triggered.connect(lambda: self._on_verification(None))
        verification_menu.addAction(self.verification_action)
        verification_menu.addSeparator()
        for area, label in AREAS.items():
            action = QAction(f"{label}...", self)
            action.setStatusTip(f"Verification checks for {label.lower()} only")
            action.triggered.connect(lambda _checked, a=area: self._on_verification(a))
            verification_menu.addAction(action)

        # Extensions menu (requires connection + Sample View open)
        extensions_menu = menubar.addMenu("&Extensions")

        self.led_2d_overview_action = QAction("&LED 2D Overview...", self)
        self.led_2d_overview_action.setStatusTip(
            "Create 2D focus-stacked overview maps at two rotation angles"
        )
        self.led_2d_overview_action.triggered.connect(self._on_led_2d_overview)
        self.led_2d_overview_action.setEnabled(False)
        extensions_menu.addAction(self.led_2d_overview_action)

        self.load_2d_overview_action = QAction("&Load 2D Overview Session...", self)
        self.load_2d_overview_action.setStatusTip(
            "Load a saved 2D Overview session for tile selection and analysis"
        )
        self.load_2d_overview_action.triggered.connect(self._on_load_2d_overview)
        extensions_menu.addAction(self.load_2d_overview_action)

        extensions_menu.addSeparator()

        self.mip_overview_action = QAction("&MIP Overview...", self)
        self.mip_overview_action.setStatusTip(
            "Load MIP files from tile acquisitions (subfolder or flat layout) "
            "to view, select tiles, and export labeled overviews"
        )
        self.mip_overview_action.triggered.connect(self._on_mip_overview)
        extensions_menu.addAction(self.mip_overview_action)

        self.psf_analysis_action = QAction("&PSF Analysis...", self)
        self.psf_analysis_action.setStatusTip(
            "Measure optical resolution (FWHM) from a 3D bead image"
        )
        self.psf_analysis_action.triggered.connect(self._on_psf_analysis)
        extensions_menu.addAction(self.psf_analysis_action)

        extensions_menu.addSeparator()

        self.union_thresholder_action = QAction("&Union of Thresholders...", self)
        self.union_thresholder_action.setStatusTip(
            "Threshold 3D volumes and generate variable-depth acquisition profiles"
        )
        self.union_thresholder_action.triggered.connect(self._on_union_thresholder)
        self.union_thresholder_action.setEnabled(False)
        extensions_menu.addAction(self.union_thresholder_action)

        extensions_menu.addSeparator()

        self.pipeline_editor_action = QAction("&Pipeline Editor...", self)
        self.pipeline_editor_action.setStatusTip(
            "Visual pipeline editor for composing acquisition and analysis workflows"
        )
        self.pipeline_editor_action.triggered.connect(self._on_pipeline_editor)
        extensions_menu.addAction(self.pipeline_editor_action)

        extensions_menu.addSeparator()

        self.stitching_action = QAction("&Tile Stitching...", self)
        self.stitching_action.setStatusTip(
            "Stitch raw acquisition tile data into a single volume"
        )
        self.stitching_action.triggered.connect(self._on_stitching)
        extensions_menu.addAction(self.stitching_action)

        self.stitching_native_action = QAction(
            "Tile Stitching (&Single Workflow)...", self
        )
        self.stitching_native_action.setStatusTip(
            "Stitch flat-layout tile acquisitions (single Workflow.txt)"
        )
        self.stitching_native_action.triggered.connect(self._on_stitching_native)
        extensions_menu.addAction(self.stitching_native_action)

        # TODO(multiview): re-enable once flamingo_stitcher.gui exports
        # MultiViewStitchingDialog again (removed by the stitcher's v0.5.4
        # revert-to-v0.5.0 crash fix). Clicking this would ImportError, so the
        # menu entry is temporarily disabled while the multiview work is WIP.
        # self.stitching_multiview_action = QAction(
        #     "Tile Stitching (&Multi-View)...", self
        # )
        # self.stitching_multiview_action.setStatusTip(
        #     "Stitch multi-angle (rotation) acquisitions into one volume"
        # )
        # self.stitching_multiview_action.triggered.connect(
        #     self._on_stitching_multiview
        # )
        # extensions_menu.addAction(self.stitching_multiview_action)

        extensions_menu.addSeparator()

        self.webcam_overview_action = QAction("&Webcam Overview...", self)
        self.webcam_overview_action.setStatusTip(
            "Capture webcam overview images, calibrate, and select tile regions"
        )
        self.webcam_overview_action.triggered.connect(self._on_webcam_overview)
        extensions_menu.addAction(self.webcam_overview_action)

        self.load_webcam_overview_action = QAction(
            "Load Webcam O&verview Session...", self
        )
        self.load_webcam_overview_action.setStatusTip(
            "Load a saved Webcam Overview session for tile selection"
        )
        self.load_webcam_overview_action.triggered.connect(
            self._on_load_webcam_overview
        )
        extensions_menu.addAction(self.load_webcam_overview_action)

        extensions_menu.addSeparator()

        # Light-sheet calibration / QC tools live under one submenu.
        lightsheet_tests_menu = extensions_menu.addMenu("&Lightsheet Tests")

        self.pixel_calibrator_action = QAction("XY &Pixel Calibrator...", self)
        self.pixel_calibrator_action.setStatusTip(
            "Measure the true XY pixel size by moving the stage and tracking "
            "image shift (MicroManager-style)"
        )
        self.pixel_calibrator_action.triggered.connect(self._on_pixel_calibrator)
        self.pixel_calibrator_action.setEnabled(False)
        lightsheet_tests_menu.addAction(self.pixel_calibrator_action)

        self.stage_repeatability_action = QAction(
            "Stage &Repeatability Testing...", self
        )
        self.stage_repeatability_action.setStatusTip(
            "Jog the stage out and back N times per axis and measure how "
            "precisely it returns (image-difference + µm return error)"
        )
        self.stage_repeatability_action.triggered.connect(self._on_stage_repeatability)
        self.stage_repeatability_action.setEnabled(False)
        lightsheet_tests_menu.addAction(self.stage_repeatability_action)

        # Deliberately NOT gated on a connection, unlike the two above: this one
        # is arithmetic, and its whole value is being able to check a plan
        # before booking rig time.
        self.aslm_timing_action = QAction("&Acquisition Timing Explorer...", self)
        self.aslm_timing_action.setStatusTip(
            "See how exposure, rolling-shutter slit width, AOI and plane "
            "spacing combine into frame rate, stage sweep speed and total "
            "acquisition time (works offline)"
        )
        self.aslm_timing_action.triggered.connect(self._on_aslm_timing)
        lightsheet_tests_menu.addAction(self.aslm_timing_action)

        # Needs the microscope: it measures what the camera actually delivered
        # and reads back what it will admit to, neither of which can be
        # answered offline.
        self.frame_probe_action = QAction("&Frame Delivery Probe...", self)
        self.frame_probe_action.setStatusTip(
            "Measure the delivered frame rate against the rate the camera "
            "reports, apply and verify an ASLM light-sheet configuration, and "
            "trace the commands being sent"
        )
        self.frame_probe_action.triggered.connect(self._on_frame_probe)
        self.frame_probe_action.setEnabled(False)
        lightsheet_tests_menu.addAction(self.frame_probe_action)

        # Help menu
        help_menu = menubar.addMenu("&Help")

        # Documentation links (open in browser)
        docs_menu = help_menu.addMenu("&Documentation")

        self._doc_links = [
            (
                "&Acquisition Workflow Guide",
                "Step-by-step guide to acquiring data",
                "https://github.com/uw-loci/Flamingo_Control/blob/main/claude-reports/acquisition-workflow-guide.md",
            ),
            (
                "&Pipeline System Reference",
                "Visual pipeline editor and execution engine reference",
                "https://github.com/uw-loci/Flamingo_Control/blob/main/claude-reports/pipeline-system.md",
            ),
        ]
        for label, tip, url in self._doc_links:
            action = QAction(label, self)
            action.setStatusTip(tip)
            action.triggered.connect(lambda checked, u=url: self._open_url(u))
            docs_menu.addAction(action)

        docs_menu.addSeparator()
        repo_action = QAction("&GitHub Repository", self)
        repo_action.setStatusTip("Open the Flamingo Control GitHub repository")
        repo_action.triggered.connect(
            lambda: self._open_url("https://github.com/uw-loci/Flamingo_Control")
        )
        docs_menu.addAction(repo_action)

        help_menu.addSeparator()

        about_action = QAction("&About", self)
        about_action.setStatusTip("About Flamingo Control")
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    def _on_microscope_setup(self):
        """Open first-run setup for whichever microscope is connected."""
        from py2flamingo.views.dialogs.microscope_setup_dialog import (
            MicroscopeSetupDialog,
        )

        dialog = MicroscopeSetupDialog(app=self.app, parent=self)
        if dialog.exec_() == dialog.Accepted:
            QMessageBox.information(
                self,
                "Microscope Setup",
                f"Settings saved for '{dialog.data.microscope_name}'.",
            )

    def _on_go_to_reference(self):
        """Send the stage to the configured recovery position.

        Confirms first: this is a real multi-axis move, and the operator is
        usually reaching for it precisely when the stage is somewhere unexpected.
        """
        mc = getattr(self.app, "movement_controller", None) if self.app else None
        if mc is None:
            QMessageBox.warning(
                self,
                "Not available",
                "No movement controller — connect to a microscope first.",
            )
            return

        target = mc.get_reference_position()
        if target is None:
            QMessageBox.warning(
                self,
                "No reference position",
                "No safe reference position has been recorded for this "
                "microscope.\n\nSet one from Edit ▸ Microscope Setup. Nothing "
                "will be guessed — an invented 'safe' position is how a stage "
                "gets driven into the sample.",
            )
            return

        answer = QMessageBox.question(
            self,
            "Go to reference position",
            f"Move the stage to the recovery position?\n\n"
            f"X={target.x:.3f}  Y={target.y:.3f}  Z={target.z:.3f}  "
            f"R={target.r:.1f}°\n\n"
            f"Y (vertical) moves first so the sample lifts clear before "
            f"anything travels sideways.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        if not mc.go_to_reference_position():
            QMessageBox.warning(
                self,
                "Move incomplete",
                "At least one axis did not reach the reference position. "
                "Check the log for which one.",
            )

    def _on_settings(self):
        """Open the application settings dialog."""
        try:
            from pathlib import Path

            from py2flamingo.services.microscope_settings_service import (
                MicroscopeSettingsService,
            )
            from py2flamingo.views.dialogs.settings_dialog import SettingsDialog

            # Prefer the application-wide MicroscopeSettingsService (from
            # config_service) so notification + stage-limit edits stay in sync
            # with the rest of the app. Fall back to a private instance only
            # if the app's settings service is unavailable.
            app_settings = (
                self.app.microscope_settings if self.app is not None else None
            )
            if app_settings is not None:
                self._settings_service = app_settings
            elif (
                not hasattr(self, "_settings_service") or self._settings_service is None
            ):
                # The microscope name comes from the connected scope, via
                # ScopeSettings.txt. It used to default to a hardcoded "n7",
                # which on any other instrument silently loaded N7's stage
                # limits. "default" is what ConfigurationService.get_microscope_name
                # already falls back to, and it resolves to a settings file that
                # does not exist — so the miss is visible instead of wrong.
                microscope_name = "default"
                if hasattr(self.connection_view, "get_current_microscope_name"):
                    name = self.connection_view.get_current_microscope_name()
                    if name:
                        microscope_name = name

                # Create settings service
                base_path = Path(__file__).parent.parent  # Go up to project root
                self._settings_service = MicroscopeSettingsService(
                    microscope_name, base_path
                )

            notification_service = None
            if self.app is not None and hasattr(self.app, "notification_service"):
                notification_service = self.app.notification_service
            if notification_service is None:
                from py2flamingo.services.notification_service import (
                    NotificationService,
                )

                notification_service = NotificationService(self._settings_service)

            dialog = SettingsDialog(
                settings_service=self._settings_service,
                notification_service=notification_service,
                parent=self,
            )
            dialog.exec_()

        except Exception as e:
            import logging

            logging.getLogger(__name__).exception(f"Error opening settings dialog: {e}")
            QMessageBox.critical(self, "Error", f"Could not open settings dialog: {e}")

    def _open_url(self, url: str):
        """Open a URL in the system default browser."""
        from PyQt5.QtCore import QUrl
        from PyQt5.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(url))

    def _show_about(self):
        """Show About dialog with application information."""
        QMessageBox.about(
            self,
            "About Flamingo Microscope Control",
            "<h3>Flamingo Microscope Control</h3>"
            "<p>MVC Architecture Edition</p>"
            "<p>Control software for Flamingo light sheet microscopes.</p>"
            "<p>Built with PyQt5 and Python.</p>"
            "<hr>"
            "<p><b>Acknowledgments</b></p>"
            "<p>3D visualization powered by <a href='https://napari.org'>napari</a>, "
            "a fast, interactive, multi-dimensional image viewer for Python.</p>",
        )

    def _show_camera_viewer(self):
        """Show Camera Live Viewer window."""
        if self.camera_live_viewer is not None:
            self.camera_live_viewer.show()
            self.camera_live_viewer.raise_()  # Bring to front
            self.camera_live_viewer.activateWindow()  # Give it focus

    def _show_image_controls(self):
        """Show Image Controls window."""
        if self.image_controls_window is not None:
            self.image_controls_window.show()
            self.image_controls_window.raise_()  # Bring to front
            self.image_controls_window.activateWindow()  # Give it focus

    def _show_jog_panel(self):
        """Open the Stage Jog Panel (delegates to FlamingoApplication)."""
        if self.app is not None:
            self.app._show_jog_panel()

    # ========== Tools Menu Handlers ==========

    def update_menu_states(self, connected: bool = False):
        """Update Tools and Extensions menu item states based on connection and Sample View.

        Args:
            connected: Whether microscope is connected
        """
        # Tools menu requires connection. The voxel test and volume scan items
        # stay disabled (see the Tools menu construction).
        self.calibrate_action.setEnabled(connected)
        self.benchmark_action.setEnabled(connected)
        self.conn_tests_menu.setEnabled(connected)

        # Extensions menu requires connection AND Sample View open
        sample_view_open = self.app is not None and self.app.sample_view is not None
        self.led_2d_overview_action.setEnabled(connected and sample_view_open)
        self.union_thresholder_action.setEnabled(connected and sample_view_open)

        # Lightsheet Tests need the microscope (stage + camera), not Sample View
        self.pixel_calibrator_action.setEnabled(connected)
        self.stage_repeatability_action.setEnabled(connected)
        self.frame_probe_action.setEnabled(connected)

        # The binning control follows the connection and the server build.
        viewer = self.camera_live_viewer
        if viewer is not None and viewer.isVisible():
            try:
                viewer.refresh_binning()
            except Exception:  # noqa: BLE001
                pass

    def _on_calibrate_objective(self):
        """Handle calibrate objective menu action.

        Uses a non-modal dialog so the user can interact with stage controls
        and camera live view while the calibration instructions are visible.
        """
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Calibrate Objective menu action triggered")

        if not self.app:
            QMessageBox.warning(self, "Error", "Application not available")
            return

        # Create non-modal message box so user can move the stage
        msg = QMessageBox(self)
        msg.setWindowTitle("Calibrate Objective XY Center")
        msg.setText(
            "This calibration helps show where the camera is capturing in 3D.\n\n"
            "Instructions:\n\n"
            "1. Open the Camera Live View\n"
            "2. Use the stage controls to move until you can see\n"
            "   the very tip of the sample holder (fine extension)\n"
            "3. Center the tip in the camera view\n"
            "4. Click Save to save this position\n\n"
            "Note: Rotation (R) should not affect centering."
        )
        msg.setIcon(QMessageBox.Information)
        save_btn = msg.addButton("Save Position", QMessageBox.AcceptRole)
        msg.addButton(QMessageBox.Cancel)
        msg.setWindowModality(Qt.NonModal)

        def on_finished():
            if msg.clickedButton() != save_btn:
                return
            try:
                movement_controller = getattr(self.app, "movement_controller", None)
                if not movement_controller:
                    raise RuntimeError("Movement controller not available")

                current_pos = movement_controller.get_position()
                if not current_pos:
                    raise RuntimeError("Could not read current position")

                from py2flamingo.services.position_preset_service import (
                    PositionPresetService,
                )

                preset_service = PositionPresetService()
                preset_service.save_preset(
                    name="Tip of sample mount",
                    position=current_pos,
                    description="Calibrated objective center position",
                )
                logger.info(f"Saved calibration: {current_pos}")
                QMessageBox.information(
                    self,
                    "Calibration Saved",
                    f"Position saved:\nX={current_pos.x:.3f}, Y={current_pos.y:.3f}, "
                    f"Z={current_pos.z:.3f}, R={current_pos.r:.1f}°",
                )

            except Exception as e:
                logger.error(f"Error during calibration: {e}", exc_info=True)
                QMessageBox.critical(self, "Error", f"Calibration failed: {e}")

        msg.finished.connect(on_finished)
        # Keep reference to prevent garbage collection
        self._calibration_dialog = msg
        msg.show()

    def _on_benchmark_3d(self):
        """Handle Benchmark 3D Viewer menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Benchmark 3D Viewer menu action triggered")

        if not self.app:
            QMessageBox.warning(self, "Error", "Application not available")
            return

        try:
            from py2flamingo.views.dialogs.performance_benchmark_dialog import (
                PerformanceBenchmarkDialog,
            )

            dialog = PerformanceBenchmarkDialog(
                voxel_storage=self.app.voxel_storage, parent=self
            )
            dialog.exec_()
        except Exception as e:
            logger.error(f"Error opening benchmark dialog: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Could not open benchmark dialog: {e}")

    def _on_debug_query(self, command_code: int, command_name: str):
        """Handle Connection Tests → Query command menu action."""
        self.connection_view.send_debug_query(command_code, command_name)

    def _on_verification(self, area=None):
        """Handle Connection Tests -> Post-update verification (one area or all)."""
        from py2flamingo.views.dialogs.verification_dialog import VerificationDialog

        dialogs = self.__dict__.setdefault("_verification_dialogs", {})
        dialog = dialogs.get(area)
        if dialog is None or not dialog.isVisible():
            dialog = VerificationDialog(self.app, self, area=area)
            dialogs[area] = dialog
        dialog.show()
        dialog.raise_()

    def _on_save_settings(self):
        """Handle Connection Tests → Save Settings menu action."""
        self.connection_view.save_settings_to_microscope()

    def _on_set_server_clock(self):
        """Connection Tests > Set Server Clock: report the offset, ask, then set."""
        connection = getattr(self.app, "connection_service", None)
        result = connection.sync_server_clock(set_clock=False) if connection else None
        if result is None:
            QMessageBox.information(
                self,
                "Set Server Clock",
                "This server build has no clock command (it was added in the "
                "2026-11-24 build), or it did not answer.",
            )
            return
        offset = result["offset_s"]
        where = "behind" if offset >= 0 else "ahead of"
        if abs(offset) <= 2.0:
            QMessageBox.information(
                self,
                "Set Server Clock",
                f"The server clock is within 2 s of this computer "
                f"({abs(offset):.1f} s {where}). Nothing to set.",
            )
            return
        answer = QMessageBox.question(
            self,
            "Set Server Clock",
            f"The server clock is {_duration_text(abs(offset))} {where} this "
            f"computer.\n\nSet the server clock from this computer's clock? "
            f"Check that this computer's own date and time are right first. "
            f"The server only does this while idle and with no other client "
            f"connected.",
        )
        if answer != QMessageBox.Yes:
            return
        result = connection.sync_server_clock(set_clock=True)
        if result is None:
            QMessageBox.warning(self, "Set Server Clock", "The server did not answer.")
        elif result["was_set"]:
            QMessageBox.information(
                self, "Set Server Clock", f"Server clock set ({result['reply']})."
            )
        else:
            QMessageBox.warning(
                self,
                "Set Server Clock",
                f"The server did not set its clock: {result['reply']}.",
            )

    # ========== Extensions Menu Handlers ==========

    def _on_led_2d_overview(self):
        """Handle LED 2D Overview menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("LED 2D Overview menu action triggered")

        if not self.app or not self.app.sample_view:
            QMessageBox.warning(
                self,
                "Sample View Required",
                "Please open the Sample View before using this extension.",
            )
            return

        try:
            from py2flamingo.views.dialogs.led_2d_overview_dialog import (
                LED2DOverviewDialog,
            )

            # Create non-modal dialog (use show() not exec_())
            # Keep reference to prevent garbage collection
            self._led_2d_overview_dialog = LED2DOverviewDialog(
                app=self.app, parent=None  # No parent so it's independent window
            )
            self._show_as_panel(
                "led_2d_overview",
                "LED 2D Overview",
                self._led_2d_overview_dialog,
            )

        except ImportError as e:
            logger.error(f"Could not import LED 2D Overview dialog: {e}")
            QMessageBox.critical(
                self,
                "Error",
                "LED 2D Overview dialog not available.\n"
                "The extension may not be fully implemented yet.",
            )
        except Exception as e:
            logger.error(f"Error opening LED 2D Overview: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open dialog: {e}")

    def _on_load_2d_overview(self):
        """Handle Load 2D Overview Session menu action."""
        import logging
        from pathlib import Path

        from PyQt5.QtWidgets import QFileDialog

        logger = logging.getLogger(__name__)
        logger.info("Load 2D Overview Session menu action triggered")

        # Get last-used path from configuration service (independent of other dialogs)
        start_path = str(Path.home())
        if self.app and hasattr(self.app, "config_service") and self.app.config_service:
            saved_path = self.app.config_service.get_led_2d_session_path()
            if saved_path:
                start_path = saved_path

        # Ask user to select a saved session folder
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select 2D Overview Session Folder",
            start_path,
            QFileDialog.ShowDirsOnly,
        )

        if not folder:
            return  # User canceled

        # Save the selected folder's parent for next time
        if self.app and hasattr(self.app, "config_service") and self.app.config_service:
            self.app.config_service.set_led_2d_session_path(str(Path(folder).parent))

        try:
            from py2flamingo.views.dialogs.led_2d_overview_result import (
                LED2DOverviewResultWindow,
            )

            folder_path = Path(folder)

            # Try to load from saved folder
            window = LED2DOverviewResultWindow.load_from_folder(
                folder_path, app=self.app
            )

            if window:
                # Keep reference to prevent garbage collection
                if not hasattr(self, "_loaded_overview_windows"):
                    self._loaded_overview_windows = []
                self._loaded_overview_windows.append(window)
                window.show()
                logger.info(f"Loaded 2D Overview session from: {folder}")
            else:
                QMessageBox.warning(
                    self,
                    "Load Failed",
                    f"Could not load 2D Overview session from:\n{folder}\n\n"
                    "Make sure this is a valid session folder with metadata.json",
                )

        except Exception as e:
            logger.error(f"Error loading 2D Overview session: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to load session:\n{e}")

    def _on_mip_overview(self):
        """Handle MIP Overview menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("MIP Overview menu action triggered")

        try:
            from py2flamingo.views.dialogs.mip_overview_dialog import MIPOverviewDialog

            self._mip_overview_dialog = MIPOverviewDialog(app=self.app, parent=self)
            self._show_as_panel(
                "mip_overview", "MIP Overview", self._mip_overview_dialog
            )
            logger.info("MIP Overview dialog opened")

        except Exception as e:
            logger.error(f"Error opening MIP Overview: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open MIP Overview:\n{e}")

    def _on_psf_analysis(self):
        """Handle PSF Analysis menu action.

        File-based (analyzes a bead image from disk), so it is always available —
        no microscope connection or Sample View required. If a Sample View is
        open, the dialog can overlay the detected beads on its viewer.
        """
        import logging

        logger = logging.getLogger(__name__)
        logger.info("PSF Analysis menu action triggered")

        try:
            from py2flamingo.views.dialogs.psf_analysis_dialog import PSFAnalysisDialog

            self._psf_analysis_dialog = PSFAnalysisDialog(app=self.app, parent=self)
            self._show_as_panel(
                "psf_analysis", "PSF Analysis", self._psf_analysis_dialog
            )
            logger.info("PSF Analysis dialog opened")

        except Exception as e:
            logger.error(f"Error opening PSF Analysis: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open PSF Analysis:\n{e}")

    def _on_union_thresholder(self):
        """Handle Union of Thresholders menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Union of Thresholders menu action triggered")

        if not self.app or not self.app.sample_view:
            QMessageBox.warning(
                self,
                "Sample View Required",
                "Please open the Sample View before using this extension.",
            )
            return

        try:
            from py2flamingo.views.dialogs.union_thresholder_dialog import (
                UnionThresholderDialog,
            )

            self._union_thresholder_dialog = UnionThresholderDialog(
                app=self.app, parent=None
            )
            self._show_as_panel(
                "union_thresholder",
                "Union Thresholder",
                self._union_thresholder_dialog,
            )

        except ImportError as e:
            logger.error(f"Could not import Union of Thresholders dialog: {e}")
            QMessageBox.critical(
                self,
                "Error",
                "Union of Thresholders dialog not available.\n"
                "The extension may not be fully implemented yet.",
            )
        except Exception as e:
            logger.error(f"Error opening Union of Thresholders: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open dialog: {e}")

    def _on_pipeline_editor(self):
        """Handle Pipeline Editor menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Pipeline Editor menu action triggered")

        if not self.app:
            QMessageBox.warning(self, "Error", "Application not available")
            return

        try:
            pipeline_controller = getattr(self.app, "pipeline_controller", None)
            if pipeline_controller:
                pipeline_controller.open_editor()
            else:
                # Lazy creation if not yet initialized
                from py2flamingo.pipeline.controllers.pipeline_controller import (
                    PipelineController,
                )
                from py2flamingo.pipeline.services.pipeline_service import (
                    PipelineService,
                )
                from py2flamingo.pipeline.ui.pipeline_editor_dialog import (
                    PipelineEditorDialog,
                )

                self.app.pipeline_service = PipelineService()
                self.app.pipeline_controller = PipelineController(
                    service=self.app.pipeline_service,
                    app=self.app,
                    editor_factory=PipelineEditorDialog,
                )
                self.app.pipeline_controller.open_editor()

        except Exception as e:
            logger.error(f"Error opening Pipeline Editor: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open Pipeline Editor:\n{e}")

    def _on_stitching(self):
        """Handle Tile Stitching menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Tile Stitching menu action triggered")

        try:
            # Stitching now lives in the standalone flamingo_stitcher package
            # (github.com/uw-loci/flamingo-stitcher) — single source of truth
            # shared with the standalone app.
            from flamingo_stitcher.gui import StitchingDialog

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_stitching_dialog")
                and self._stitching_dialog is not None
            ):
                self._show_as_panel(
                    "stitching", "Tile Stitching", self._stitching_dialog
                )
                return

            self._stitching_dialog = StitchingDialog(
                parent=None, geometry_manager=self._geometry_manager
            )
            self._stitching_dialog.load_stitched_requested.connect(
                self._on_load_stitched_from_dialog
            )
            self._show_as_panel("stitching", "Tile Stitching", self._stitching_dialog)

        except Exception as e:
            logger.error(f"Error opening Tile Stitching: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open Tile Stitching:\n{e}")

    def _on_stitching_native(self):
        """Handle Tile Stitching (Native) menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Tile Stitching (Single Workflow) menu action triggered")

        try:
            from flamingo_stitcher.gui import NativeStitchingDialog

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_stitching_native_dialog")
                and self._stitching_native_dialog is not None
            ):
                self._show_as_panel(
                    "stitching_native",
                    "Tile Stitching (Single Workflow)",
                    self._stitching_native_dialog,
                )
                return

            self._stitching_native_dialog = NativeStitchingDialog(
                parent=None, geometry_manager=self._geometry_manager
            )
            self._stitching_native_dialog.load_stitched_requested.connect(
                self._on_load_stitched_from_dialog
            )
            self._show_as_panel(
                "stitching_native",
                "Tile Stitching (Single Workflow)",
                self._stitching_native_dialog,
            )

        except Exception as e:
            logger.error(
                f"Error opening Tile Stitching (Single Workflow): {e}", exc_info=True
            )
            QMessageBox.critical(
                self, "Error", f"Failed to open Tile Stitching (Single Workflow):\n{e}"
            )

    def _on_stitching_multiview(self):
        """Handle Tile Stitching (Multi-View) menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Tile Stitching (Multi-View) menu action triggered")

        try:
            from flamingo_stitcher.gui import MultiViewStitchingDialog

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_stitching_multiview_dialog")
                and self._stitching_multiview_dialog is not None
            ):
                self._show_as_panel(
                    "stitching_multiview",
                    "Tile Stitching (Multi-View)",
                    self._stitching_multiview_dialog,
                )
                return

            self._stitching_multiview_dialog = MultiViewStitchingDialog(
                parent=None, geometry_manager=self._geometry_manager
            )
            self._stitching_multiview_dialog.load_stitched_requested.connect(
                self._on_load_stitched_from_dialog
            )
            self._show_as_panel(
                "stitching_multiview",
                "Tile Stitching (Multi-View)",
                self._stitching_multiview_dialog,
            )

        except Exception as e:
            logger.error(
                f"Error opening Tile Stitching (Multi-View): {e}", exc_info=True
            )
            QMessageBox.critical(
                self, "Error", f"Failed to open Tile Stitching (Multi-View):\n{e}"
            )

    def _on_webcam_overview(self):
        """Handle Webcam Overview menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Webcam Overview menu action triggered")

        try:
            from py2flamingo.views.dialogs.webcam_overview_dialog import (
                WebcamOverviewDialog,
            )

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_webcam_overview_dialog")
                and self._webcam_overview_dialog is not None
            ):
                self._show_as_panel(
                    "webcam_overview", "Webcam Overview", self._webcam_overview_dialog
                )
                return

            self._webcam_overview_dialog = WebcamOverviewDialog(
                app=self.app, parent=None
            )
            self._show_as_panel(
                "webcam_overview", "Webcam Overview", self._webcam_overview_dialog
            )

        except Exception as e:
            logger.error(f"Error opening Webcam Overview: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to open Webcam Overview:\n{e}")

    def _on_aslm_timing(self):
        """Open the offline acquisition-timing calculator."""
        from py2flamingo.views.dialogs.aslm_timing_dialog import ASLMTimingDialog

        dialog = ASLMTimingDialog(self)
        dialog.exec_()

    def _on_frame_probe(self):
        """Open the Frame Delivery Probe."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Frame Delivery Probe menu action triggered")

        try:
            from py2flamingo.views.dialogs.frame_delivery_probe_dialog import (
                FrameDeliveryProbeDialog,
            )

            dialog = FrameDeliveryProbeDialog(app=self.app, parent=None)
            self._show_as_panel("frame_probe", "Frame Delivery Probe", dialog)
        except Exception as e:
            logger.error(f"Error opening Frame Delivery Probe: {e}", exc_info=True)
            QMessageBox.critical(
                self, "Error", f"Failed to open Frame Delivery Probe:\n{e}"
            )

    def _on_pixel_calibrator(self):
        """Handle XY Pixel Calibrator menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("XY Pixel Calibrator menu action triggered")

        try:
            from py2flamingo.views.dialogs.pixel_calibrator_dialog import (
                PixelCalibratorDialog,
            )

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_pixel_calibrator_dialog")
                and self._pixel_calibrator_dialog is not None
            ):
                self._show_as_panel(
                    "pixel_calibrator",
                    "XY Pixel Calibrator",
                    self._pixel_calibrator_dialog,
                )
                return

            self._pixel_calibrator_dialog = PixelCalibratorDialog(
                app=self.app, parent=None
            )
            self._show_as_panel(
                "pixel_calibrator", "XY Pixel Calibrator", self._pixel_calibrator_dialog
            )

        except Exception as e:
            logger.error(f"Error opening Pixel Calibrator: {e}", exc_info=True)
            QMessageBox.critical(
                self, "Error", f"Failed to open Pixel Calibrator:\n{e}"
            )

    def _on_stage_repeatability(self):
        """Handle Stage Repeatability Testing menu action."""
        import logging

        logger = logging.getLogger(__name__)
        logger.info("Stage Repeatability Testing menu action triggered")

        try:
            from py2flamingo.views.dialogs.stage_repeatability_dialog import (
                StageRepeatabilityDialog,
            )

            # Reuse existing dialog if still open
            if (
                hasattr(self, "_stage_repeatability_dialog")
                and self._stage_repeatability_dialog is not None
            ):
                self._show_as_panel(
                    "stage_repeatability",
                    "Stage Repeatability",
                    self._stage_repeatability_dialog,
                )
                return

            self._stage_repeatability_dialog = StageRepeatabilityDialog(
                app=self.app, parent=None
            )
            self._show_as_panel(
                "stage_repeatability",
                "Stage Repeatability",
                self._stage_repeatability_dialog,
            )

        except Exception as e:
            logger.error(f"Error opening Stage Repeatability: {e}", exc_info=True)
            QMessageBox.critical(
                self, "Error", f"Failed to open Stage Repeatability:\n{e}"
            )

    def _on_load_webcam_overview(self):
        """Handle Load Webcam Overview Session menu action."""
        import logging
        from pathlib import Path

        from PyQt5.QtWidgets import QFileDialog

        logger = logging.getLogger(__name__)
        logger.info("Load Webcam Overview Session menu action triggered")

        # Get last-used path
        start_path = str(Path.home())
        if self.app and hasattr(self.app, "config_service") and self.app.config_service:
            saved_path = self.app.config_service.get_webcam_session_path()
            if saved_path:
                start_path = saved_path

        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Webcam Overview Session Folder",
            start_path,
            QFileDialog.ShowDirsOnly,
        )

        if not folder:
            return

        # Save parent for next time
        if self.app and hasattr(self.app, "config_service") and self.app.config_service:
            self.app.config_service.set_webcam_session_path(str(Path(folder).parent))

        try:
            from py2flamingo.views.dialogs.webcam_overview_result import (
                WebcamOverviewResultWindow,
            )

            folder_path = Path(folder)
            window = WebcamOverviewResultWindow.load_from_folder(
                folder_path, app=self.app
            )

            if window:
                if not hasattr(self, "_loaded_webcam_windows"):
                    self._loaded_webcam_windows = []
                self._loaded_webcam_windows.append(window)
                window.show()
                logger.info(f"Loaded Webcam Overview session from: {folder}")
            else:
                QMessageBox.warning(
                    self,
                    "Load Failed",
                    f"Could not load Webcam Overview session from:\n{folder}\n\n"
                    "Make sure this is a valid webcam session .zarr folder.",
                )

        except Exception as e:
            logger.error(f"Error loading Webcam Overview session: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to load session:\n{e}")

    def _on_load_stitched_from_dialog(self, output_path: str):
        """Handle stitching dialog request to load output into SampleView."""
        import logging

        logger = logging.getLogger(__name__)

        if not self.app:
            QMessageBox.warning(self, "Error", "Application not available")
            return

        # Open SampleView if not already open
        if self.app.sample_view is None:
            try:
                self.app._open_sample_view()
            except Exception as e:
                logger.error(f"Could not open Sample View: {e}", exc_info=True)
                QMessageBox.critical(self, "Error", f"Could not open Sample View:\n{e}")
                return

        # Load stitched data
        try:
            self.app.sample_view._load_stitched_from_path(output_path)
        except Exception as e:
            logger.error(f"Error loading stitched data: {e}", exc_info=True)
            QMessageBox.critical(self, "Error", f"Failed to load stitched data:\n{e}")

    def _on_tab_changed(self, index: int) -> None:
        """Handle tab change event - log which tab user switched to.

        Args:
            index: Index of the newly selected tab
        """
        import logging

        logger = logging.getLogger(__name__)
        tab_name = self.tabs.tabText(index)
        logger.info(f"User switched to tab: {tab_name}")

    def showEvent(self, event: QShowEvent) -> None:
        """Handle window show event - restore geometry on first show.

        Args:
            event: QShowEvent instance
        """
        super().showEvent(event)

        # Restore geometry only on first show
        if not self._geometry_restored and self._geometry_manager:
            restored = self._geometry_manager.restore_geometry("MainWindow", self)
            if restored:
                import logging

                logging.getLogger(__name__).info(
                    "Restored MainWindow geometry from saved state"
                )
            self._geometry_restored = True

    def _confirm_close_while_running(self) -> bool:
        """True to go on closing. Asks when an acquisition or the queue runs."""
        app = self.app
        if app is None:
            return True
        queue = getattr(app, "workflow_queue_service", None)
        queue_running = bool(queue is not None and queue.is_running)
        acquiring = bool(getattr(app, "is_acquisition_in_progress", False))
        if not (queue_running or acquiring):
            return True
        what = "The workflow queue" if queue_running else "An acquisition"
        reply = QMessageBox.question(
            self,
            "Acquisition running",
            f"{what} is still running.\n\nClosing stops it: the stage is "
            "halted, the server workflow is stopped and the lights are turned "
            "off. Close anyway?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return False
        self._close_stops_acquisition = True
        # Cancel the client side first (queue, LED overview), so nothing sends
        # a next step while the safe state goes out.
        try:
            from py2flamingo.services import stage_motion_gate

            stage_motion_gate.run_stop_hooks()
        except Exception:  # noqa: BLE001 - closing must go on
            pass
        return True

    def closeEvent(self, event: QCloseEvent) -> None:
        """Handle window close event.

        This method is called when the user closes the main window.
        It saves window geometry, properly closes all child windows,
        and stops background threads before exiting the application.

        Args:
            event: QCloseEvent instance
        """
        import logging

        logger = logging.getLogger(__name__)

        # A running client acquisition or workflow queue is stopped by a
        # close (stage halted, workflow stopped, lights off): ask first.
        self._close_stops_acquisition = False
        if not self._confirm_close_while_running():
            event.ignore()
            logger.info("Close canceled: an acquisition is still running")
            return

        logger.info("Main window closing - cleaning up...")

        # Close sample_view first so it can save its dialog state
        # (must happen BEFORE save_all() is called)
        if (
            self.app
            and hasattr(self.app, "sample_view")
            and self.app.sample_view is not None
        ):
            try:
                self.app.sample_view.close()  # Triggers closeEvent which saves state
                logger.info("Closed sample view (saved dialog state)")
            except Exception as e:
                logger.error(f"Error closing sample view: {e}")

        # Save window geometry and persist ALL saved data to disk
        if self._geometry_manager:
            try:
                self._geometry_manager.save_geometry("MainWindow", self)
                self._geometry_manager.save_all()  # Persist to disk
                logger.info("Saved MainWindow geometry and persisted to disk")
            except Exception as e:
                logger.error(f"Error saving MainWindow geometry: {e}")

        # Stop camera acquisition if running
        if self.camera_live_viewer is not None:
            try:
                # Stop live view to terminate background acquisition thread
                if hasattr(self.camera_live_viewer, "camera_controller"):
                    self.camera_live_viewer.camera_controller.stop_live_view()
                    logger.info("Stopped camera acquisition")
            except Exception as e:
                logger.error(f"Error stopping camera acquisition: {e}")

        # Lights off whether or not live view was running (a laser switched on
        # from the Laser panel stayed on before 2026-11-22). The stage is
        # halted only if a client acquisition is running; while only a server
        # workflow runs nothing is sent (services/safe_state.leave_safe).
        try:
            from py2flamingo.services import safe_state

            connection = getattr(self.app, "connection_service", None)
            if connection is not None:
                safe_state.leave_safe(
                    connection,
                    "main window closed",
                    stop_everything=getattr(self, "_close_stops_acquisition", False),
                )
        except Exception as e:
            logger.error(f"Error putting the instrument in a safe state: {e}")

        # Close all child windows properly (not just hide)
        # Set a flag to force actual closure instead of hiding
        if self.camera_live_viewer is not None:
            try:
                # Directly close without triggering closeEvent's hide logic
                self.camera_live_viewer.destroy()
                logger.info("Closed camera live viewer")
            except Exception as e:
                logger.error(f"Error closing camera live viewer: {e}")

        if self.image_controls_window is not None:
            try:
                self.image_controls_window.destroy()
                logger.info("Closed image controls window")
            except Exception as e:
                logger.error(f"Error closing image controls window: {e}")

        # Accept the close event
        event.accept()

        # Quit the application to ensure clean exit
        QApplication.quit()


def _duration_text(seconds: float) -> str:
    """``"7 h 21 min"``, ``"3 min 5 s"``, ``"12.4 s"``."""
    if seconds < 60:
        return f"{seconds:.1f} s"
    total = int(round(seconds))
    hours, minutes, secs = total // 3600, (total % 3600) // 60, total % 60
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {secs} s"
