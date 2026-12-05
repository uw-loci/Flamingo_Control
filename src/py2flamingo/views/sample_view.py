"""
Sample View - Integrated Sample Interaction Window.

Combines all elements needed for sample viewing and interaction:
- Live camera feed with embedded display controls
- 3D volume visualization (napari)
- Position sliders for stage control
- Illumination controls (always visible)
- MIP plane views with click-to-move
- Workflow progress placeholder
- Dialog launcher buttons
"""

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

import numpy as np
import yaml
from PyQt5.QtCore import Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import (
    QCloseEvent,
    QDoubleValidator,
    QFont,
    QHideEvent,
    QIcon,
    QImage,
    QPixmap,
    QShowEvent,
)
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from py2flamingo.resources import get_app_icon
from py2flamingo.services.window_geometry_manager import PersistentDialog
from py2flamingo.visualization.stitch_metadata_file import find_stitch_metadata
from py2flamingo.visualization.tile_processing_worker import (
    TileFrameBuffer,
    TileProcessingWorker,
)

if TYPE_CHECKING:
    from py2flamingo.services.window_geometry_manager import WindowGeometryManager

from superqt import QRangeSlider

# Import camera state for live view control
from py2flamingo.controllers.camera_controller import CameraState
from py2flamingo.services.position_preset_service import PositionPresetService
from py2flamingo.views.chamber_visualization_manager import ChamberVisualizationManager
from py2flamingo.views.dialogs.viewer_controls_dialog import ViewerControlsDialog
from py2flamingo.views.laser_led_control_panel import LaserLEDControlPanel
from py2flamingo.views.widgets.colors import ERROR_COLOR, SUCCESS_COLOR, WARNING_BG
from py2flamingo.views.widgets.slice_plane_viewer import AXIS_COLORS, SlicePlaneViewer


def orient_stitched_volume(
    resampled, native_shape_zyx, voxel_um_zyx, sc_xyz, orientation
):
    """Place a stitched volume into the per-microscope oriented display frame.

    The stitched volume is stored in stage (Z, Y, X) = (detection, vertical,
    illumination) order; the display cache is napari (depth, vertical,
    horizontal). Transpose ``resampled`` so its axes match the display frame,
    then flip each axis whose orientation is NOT flipped (storage = -display:
    increasing stage index -> decreasing display index). Also returns the
    volume's world bbox (µm) ordered per display axis.

    Legacy orientation => identity transpose + the old Z(always)/X(not-invert_x)
    flips, and world_min/max in (Z, Y, X) order — bit-for-bit unchanged.

    Args:
        resampled: the display-voxel-resampled array in (Z, Y, X) order.
        native_shape_zyx / voxel_um_zyx: native volume shape / voxel (for extents).
        sc_xyz: sample_region_center as (X, Y, Z) µm.
        orientation: AxisOrientation for the active scope.

    Returns:
        (oriented_array, world_min, world_max) — arrays in display order.
    """
    arr_axis = {"z": 0, "y": 1, "x": 2}
    perm = tuple(arr_axis[orientation.stage_axis_for(i)] for i in range(3))
    out = np.transpose(resampled, perm)
    for i in range(3):
        if not orientation.per_display_axis[i].flip:
            out = np.flip(out, axis=i)

    sc = {"x": sc_xyz[0], "y": sc_xyz[1], "z": sc_xyz[2]}
    ext = {
        "z": native_shape_zyx[0] * voxel_um_zyx[0],
        "y": native_shape_zyx[1] * voxel_um_zyx[1],
        "x": native_shape_zyx[2] * voxel_um_zyx[2],
    }
    stages = [orientation.stage_axis_for(i) for i in range(3)]
    world_min = np.array([sc[s] - ext[s] / 2 for s in stages], dtype=float)
    world_max = np.array([sc[s] + ext[s] / 2 for s in stages], dtype=float)
    return out, world_min, world_max


def plan_microscope_change(active, new, has_data):
    """Decide what to do when connecting to microscope ``new``.

    Returns one of:
      * ``"none"``   — no change needed (same scope, or no name known).
      * ``"reinit"`` — re-init the viewer for ``new`` silently (no data at risk).
      * ``"ask"``    — data is loaded; prompt the user before re-initing.

    Pure (no side effects) so the decision is unit-testable without a GUI.
    """
    if not new or (active and str(new).lower() == str(active).lower()):
        return "none"
    return "ask" if has_data else "reinit"


logger = logging.getLogger(__name__)


def acquired_center_xyz_um(metadata: dict, shape_zyx, voxel_zyx):
    """Stage-frame center (x, y, z) µm of a stitched volume, or None.

    Returns None when the file does not describe its own coordinate frame, in
    which case the caller should fall back to centering the data in the chamber
    — guessing a position from an undescribed frame is how a volume ends up
    mirrored and meters from where it belongs.

    The frame descriptor (``world_frame``, stitcher v0.9.20+) matters because
    tile placement can NEGATE world X or Y: a mosaic spanning stage X
    2.34-8.35 mm is written with ``origin_um.x = -8350``. Undo that here and
    the origin is a real stage coordinate again.
    """
    frame = (metadata or {}).get("world_frame")
    origin = (metadata or {}).get("origin_um")
    if not isinstance(frame, dict) or not origin or len(origin) != 3:
        return None
    try:
        o_z, o_y, o_x = (float(v) for v in origin)
        ext_z = float(shape_zyx[0]) * float(voxel_zyx[0])
        ext_y = float(shape_zyx[1]) * float(voxel_zyx[1])
        ext_x = float(shape_zyx[2]) * float(voxel_zyx[2])
    except (TypeError, ValueError, IndexError):
        return None

    # Center in the WORLD frame the stitcher wrote...
    cx, cy, cz = o_x + ext_x / 2.0, o_y + ext_y / 2.0, o_z + ext_z / 2.0
    # ...then back to stage coordinates.
    if frame.get("x_axis_negated"):
        cx = -cx
    if frame.get("y_axis_negated"):
        cy = -cy
    return (cx, cy, cz)


def acquired_angle_deg(metadata: dict):
    """The rotation the sample was physically at, or None if not recorded."""
    frame = (metadata or {}).get("world_frame")
    if isinstance(frame, dict) and frame.get("acquisition_angle_deg") is not None:
        try:
            return float(frame["acquisition_angle_deg"])
        except (TypeError, ValueError):
            return None
    angles = (metadata or {}).get("angles_deg")
    if isinstance(angles, (list, tuple)) and len(angles) == 1:
        try:
            return float(angles[0])
        except (TypeError, ValueError):
            return None
    return None


def _stitched_channel_slot(ch_id) -> int:
    """Map a stitched channel id to a viewer channel slot.

    The stitcher labels split-illumination output channels ``"<ch>_I<side>"``
    ("3_I0", "3_I1") — one output channel per light path from a single laser.
    Those are strings, and the viewer's ``display_cache`` is keyed by INTEGER
    slots, so every such channel failed the ``ch_id not in display_cache``
    test and was skipped. The load then reported success having loaded
    nothing: "Loaded 0 channel(s): []". Not Imaris-specific — it hit any
    split-illumination stitch, OME-Zarr included.

    The viewer already has side-aware slots for exactly this: 0-3 are the
    left-side lasers, 4-7 the same lasers on the right path, 8 the LED. So
    ``3_I0`` -> 3 and ``3_I1`` -> 7, matching ``_raw_file_key``'s
    ``channel + 4 * illum``. Anything unrecognized falls back to 0 rather than
    dropping the channel — a mis-slotted volume is visible and fixable, a
    silently discarded one is neither.
    """
    if isinstance(ch_id, (int, np.integer)):
        return int(ch_id)
    text = str(ch_id).strip()
    if "_I" in text:
        base, _, side = text.partition("_I")
        try:
            return int(base) + 4 * int(side)
        except ValueError:
            logger.warning(f"Unparseable stitched channel id {ch_id!r}; using slot 0")
            return 0
    try:
        return int(text)
    except ValueError:
        logger.warning(f"Unparseable stitched channel id {ch_id!r}; using slot 0")
        return 0


class SampleView(QWidget):
    """
    Integrated sample viewing and interaction window.

    Combines live camera, 3D visualization, MIP plane views,
    position sliders, and illumination controls in a single interface.
    """

    # Signal to deliver background visualization results to GUI thread
    # Dict maps channel_id → transformed volume (numpy array)
    _viz_results_ready = pyqtSignal(dict)

    def __init__(
        self,
        camera_controller,
        movement_controller,
        laser_led_controller,
        voxel_storage=None,
        image_controls_window=None,
        geometry_manager: "WindowGeometryManager" = None,
        configuration_service=None,
        parent=None,
    ):
        """
        Initialize Sample View.

        Args:
            camera_controller: CameraController instance
            movement_controller: MovementController instance
            laser_led_controller: LaserLEDController instance
            voxel_storage: Optional DualResolutionVoxelStorage instance
            image_controls_window: Optional ImageControlsWindow for advanced settings
            geometry_manager: Optional WindowGeometryManager for saving/restoring geometry
            configuration_service: Optional ConfigurationService for path persistence
            parent: Parent widget
        """
        super().__init__(parent)

        self.camera_controller = camera_controller
        self.movement_controller = movement_controller
        self.laser_led_controller = laser_led_controller
        # Position-control enable state is the AND of three conditions; each is
        # tracked separately so motion_stopped can't re-enable controls that
        # should stay locked during acquisition or while disconnected.
        self._connected = False
        self._acquisition_locked = False
        self._stage_moving = False
        self.voxel_storage = voxel_storage
        # Which microscope the data currently in the viewer was collected on
        # (None when empty). Set when data is loaded/captured; used by the
        # connect-time reload prompt. `_active_microscope` (the scope the current
        # orientation is built for) is set in _load_visualization_config.
        self._data_microscope: Optional[str] = None
        self._active_microscope: Optional[str] = None
        self.image_controls_window = image_controls_window
        self._geometry_manager = geometry_manager
        self._configuration_service = configuration_service
        self._geometry_restored = False
        self._dialog_state_restored = False
        self.logger = logging.getLogger(__name__)

        # napari viewer and channel layers (owned by Sample View)
        self.viewer = None
        self.channel_layers = {}

        # Display state
        self._current_image: Optional[np.ndarray] = None
        self._colormap = "Grayscale"
        self._auto_scale = True
        self._intensity_min = 0
        self._intensity_max = 65535

        # Image transformation state (driven by the Live View Settings /
        # Image Controls window). Applied in _update_live_display().
        self._rotation = 0  # 0, 90, 180, 270
        self._flip_horizontal = False
        self._flip_vertical = False
        self._show_crosshair = False

        # Auto-contrast algorithm parameters
        self._auto_contrast_interval = 1.0  # seconds between adjustments
        self._saturation_threshold = 0.20  # 20% of pixels saturated triggers raise
        self._low_brightness_threshold = 0.05  # <5% bright pixels triggers lower
        self._brightness_reference = 0.70  # 70% of max is "bright"
        self._saturation_percentile = 0.95  # pixels >= 95% of max are "saturated"
        self._last_contrast_adjustment = 0.0  # timestamp of last adjustment
        self._auto_contrast_max = 65535  # current auto-determined max (min stays 0)

        # Stage limits (will be populated from movement controller)
        self._stage_limits = None

        # Position slider scale factors (for int conversion)
        self._slider_scale = 1000  # 3 decimal places

        # Load visualization config for axis inversion settings
        self._config = self._load_visualization_config()
        self._invert_x = self._config.get("stage_control", {}).get(
            "invert_x_default", False
        )

        # Number of channels (from config)
        self._num_channels = len(self._config.get("channels", []))
        if self._num_channels == 0:
            self._num_channels = 4

        # Channel visibility/contrast state - load from config
        self._channel_states = self._load_channel_settings_from_config()

        # Live view state
        self._live_view_active = False

        # Tile workflow integration state
        self._tile_workflow_active = False
        self._expected_tiles = []  # List of tile positions
        self._accumulated_zstacks = {}  # (x,y) -> frame count
        self._current_channel = 0  # Default to channel 0 (405nm)

        # Chamber visualization manager (3D viewer, chamber geometry, data layers)
        self._chamber_viz = ChamberVisualizationManager(
            voxel_storage=voxel_storage,
            config=self._config,
            invert_x=self._invert_x,
            slider_scale=self._slider_scale,
        )
        # Backward-compat references (set properly after embed_viewer)
        self.viewer = None
        self.channel_layers = {}

        # Expose manager state that other methods still read directly
        self.coord_mapper = None  # Will be set from voxel_storage

        # Stage position tracking for dynamic 3D updates
        # Default: center X/Z, Y places holder tip just inside the visual top
        # of the chamber.  Y is inverted in napari (Y=0 = visual top).
        # napari_y = (y_range_max - chamber_y) / voxel_size, so large chamber_y
        # → small napari_y (near top).  We want the tip ~1mm inside the top.
        stage_ctrl = self._config.get("stage_control", {})
        x_range = stage_ctrl.get("x_range_mm", [1.0, 12.31])
        y_range = stage_ctrl.get("y_range_mm", [0.0, 14.0])
        z_range = stage_ctrl.get("z_range_mm", [12.5, 26.0])
        stage_y_offset = (
            self._chamber_viz.STAGE_Y_AT_OBJECTIVE
            - self._chamber_viz.OBJECTIVE_CHAMBER_Y_MM
        )  # 0.45mm
        # chamber_y = y_range_max - 1mm (just inside top), then convert to stage_y
        default_chamber_y = y_range[1] - 1.0
        self.last_stage_position = {
            "x": (x_range[0] + x_range[1]) / 2,
            "y": default_chamber_y + stage_y_offset,
            "z": (z_range[0] + z_range[1]) / 2,
            "r": 0,
        }
        self._pending_stage_update = None

        # Focal point for 2D plane click-to-move (set by _update_plane_overlays)
        # These are the coordinates where the objective focuses (data capture point)
        self._focal_point = None  # (obj_x, obj_y_viz, obj_z) in view coords
        # Computed stage targets per plane for stale-check (set by _on_plane_click)
        self._plane_stage_targets = {}  # plane -> Position

        # Load objective calibration from presets
        self._chamber_viz.load_objective_calibration()

        # Setup window - sized for 3-column layout
        self.setWindowTitle("Sample View")
        self.setWindowIcon(get_app_icon())  # Use flamingo icon
        self.setMinimumSize(1000, 800)
        self.resize(1200, 900)

        # Setup UI
        self._setup_ui()

        # Connect signals
        self._connect_signals()

        # Initialize stage limits
        self._init_stage_limits()

        # Embed 3D viewer from existing window (if available)
        # Chamber geometry + data layers are deferred to the next event loop
        # iteration so the window can appear without blocking.  Plane overlays
        # are set up in _on_3d_viewer_ready() once layers exist.
        self._embed_3d_viewer()

        # Update live view button state
        self._update_live_view_state()

        # Timer to update zoom display and other info
        self._info_timer = QTimer(self)
        self._info_timer.timeout.connect(self._update_info_displays)
        self._info_timer.start(500)  # Update every 500ms

        # Debounced timer for channel availability checks
        self._channel_availability_timer = QTimer(self)
        self._channel_availability_timer.setSingleShot(True)
        self._channel_availability_timer.setInterval(500)
        self._channel_availability_timer.timeout.connect(
            self._update_channel_availability
        )

        # Debounced timer for visualization updates during acquisition
        self._visualization_update_timer = QTimer(self)
        self._visualization_update_timer.setSingleShot(True)
        self._visualization_update_timer.setInterval(
            500
        )  # Update 500ms after last frame
        self._visualization_update_timer.timeout.connect(self._update_visualization)

        # Background visualization update machinery
        self._viz_update_in_progress = False  # Guard against concurrent bg updates
        self._viz_results_ready.connect(self._apply_visualization_results)

        # Throttled timer for stage position → 3D visualization updates (20 FPS max)
        self._stage_update_timer = QTimer(self)
        self._stage_update_timer.setInterval(50)
        self._stage_update_timer.timeout.connect(self._process_pending_stage_update)

        self.logger.info("SampleView initialized")

    def _load_visualization_config(self) -> Dict[str, Any]:
        """Load the visualization config, with the per-microscope overlay applied.

        Resolves through the same ``resolve_visualization_config`` the storage
        factory uses (keyed on ``get_microscope_name()``), so the display and the
        storage can never disagree on the active orientation.
        """
        name = None
        try:
            if self._configuration_service is not None:
                name = self._configuration_service.get_microscope_name()
        except Exception as e:  # noqa: BLE001 - fall back to the base config
            self.logger.debug(f"Could not read microscope name: {e}")
        # Record which microscope the current orientation/storage is built for
        # (used to detect a change on connect — see on_microscope_connected).
        self._active_microscope = name or "default"
        try:
            from py2flamingo.visualization.voxel_storage_factory import (
                resolve_visualization_config,
            )

            config = resolve_visualization_config(microscope_name=name)
            self.logger.info(
                "Loaded visualization config (microscope=%s)", name or "default"
            )
            return config
        except Exception as e:
            self.logger.warning(f"Could not load visualization config: {e}")

        # Return default config if anything went wrong
        return {
            "stage_control": {
                "invert_x_default": False,
                "invert_z_default": False,
            }
        }

    def set_objective_calibration(self, x: float, y: float, z: float, r: float = 0):
        """Set and save the objective XY calibration point.

        Args:
            x, y, z: Stage position in mm when sample holder tip is centered in live view
            r: Rotation angle (stored but not critical for calibration)
        """
        self._chamber_viz.set_objective_calibration(x, y, z, r)

    def _load_channel_settings_from_config(self) -> Dict[int, Dict[str, Any]]:
        """Load channel settings (contrast, visibility) from visualization config.

        Returns:
            Dictionary mapping channel index to settings dict with:
            - visible: bool
            - contrast_min: int
            - contrast_max: int
        """
        channel_states = {}
        channels_config = self._config.get("channels", [])

        for i in range(self._num_channels):
            # Find channel config by id
            channel_config = None
            for ch in channels_config:
                if ch.get("id") == i:
                    channel_config = ch
                    break

            if channel_config:
                channel_states[i] = {
                    "visible": channel_config.get("default_visible", True),
                    "contrast_min": channel_config.get("default_contrast_min", 0),
                    "contrast_max": channel_config.get("default_contrast_max", 65535),
                }
                self.logger.debug(
                    f"Loaded channel {i} settings from config: {channel_states[i]}"
                )
            else:
                # Default if not in config
                channel_states[i] = {
                    "visible": True,
                    "contrast_min": 0,
                    "contrast_max": 65535,
                }

        # Also load live display settings for the main display
        live_config = self._config.get("live_display", {})
        self._intensity_min = live_config.get("default_contrast_min", 0)
        self._intensity_max = live_config.get("default_contrast_max", 65535)
        self._auto_scale = live_config.get("auto_scale", True)

        self.logger.info(f"Loaded channel and live display settings from config")

        return channel_states

    def _setup_ui(self) -> None:
        """Create and layout all UI components."""
        main_layout = QHBoxLayout()
        main_layout.setSpacing(8)
        main_layout.setContentsMargins(8, 8, 8, 8)

        # ========== LEFT COLUMN: Live Camera + Display + Illumination ==========
        left_column = QVBoxLayout()
        left_column.setSpacing(6)

        # Live Camera Feed (4:3 aspect ratio)
        left_column.addWidget(self._create_live_feed_section())

        # Display controls row: Range controls + Settings button
        display_row = QHBoxLayout()
        display_row.addWidget(self._create_range_controls(), stretch=1)

        # Small "Live View Settings" button next to display controls
        self.live_settings_btn = QPushButton("Settings")
        self.live_settings_btn.setToolTip("Open Live View Settings dialog")
        self.live_settings_btn.clicked.connect(self._on_live_settings_clicked)
        self.live_settings_btn.setMaximumWidth(70)
        self.live_settings_btn.setStyleSheet(
            "QPushButton { padding: 4px 8px; font-size: 9pt; }"
        )
        display_row.addWidget(self.live_settings_btn)

        left_column.addLayout(display_row)

        # Illumination Controls
        left_column.addWidget(self._create_illumination_section())

        # Live View toggle + connection status indicator row
        live_row = QHBoxLayout()
        live_row.setSpacing(8)

        self.live_view_toggle_btn = QPushButton("Start Live")
        self.live_view_toggle_btn.setCheckable(True)
        self.live_view_toggle_btn.clicked.connect(self._on_live_view_toggle)
        self.live_view_toggle_btn.setStyleSheet(
            f"QPushButton {{ background-color: {SUCCESS_COLOR}; color: white; "
            f"font-weight: bold; padding: 6px 12px; font-size: 10pt; }}"
            f"QPushButton:checked {{ background-color: {ERROR_COLOR}; }}"
        )
        self.live_view_toggle_btn.setMaximumWidth(120)
        live_row.addWidget(self.live_view_toggle_btn)

        # Connection status indicator
        self._connection_status_label = QLabel("Not connected")
        self._connection_status_label.setStyleSheet(
            "color: gray; font-size: 9pt; font-style: italic;"
        )
        live_row.addWidget(self._connection_status_label)
        live_row.addStretch()

        left_column.addLayout(live_row)

        left_column.addStretch()

        left_widget = QWidget()
        left_widget.setLayout(left_column)
        left_widget.setMinimumWidth(380)
        left_widget.setMaximumWidth(450)
        main_layout.addWidget(left_widget)

        # ========== CENTER COLUMN: 3D View (tall/vertical) ==========
        center_column = QVBoxLayout()
        center_column.setSpacing(6)

        # 3D Volume View (tall for vertical chamber)
        center_column.addWidget(self._create_3d_view_section(), stretch=1)

        # Position Sliders below 3D view
        center_column.addWidget(self._create_position_sliders())

        center_widget = QWidget()
        center_widget.setLayout(center_column)
        main_layout.addWidget(center_widget, stretch=1)

        # ========== RIGHT COLUMN: Plane Views + Channel Controls ==========
        right_column = QVBoxLayout()
        right_column.setSpacing(6)

        # Plane views with XY and YZ side by side (XZ on top)
        right_column.addWidget(self._create_plane_views_section())

        # Channel controls for 4 viewers (contrast + visibility)
        right_column.addWidget(self._create_channel_controls())

        # Viewer Controls button
        self.viewer_controls_btn = QPushButton("Viewer Controls")
        self.viewer_controls_btn.clicked.connect(self._on_viewer_controls_clicked)
        right_column.addWidget(self.viewer_controls_btn)

        # Workflow Progress
        right_column.addWidget(self._create_workflow_progress())

        # Button bar
        right_column.addWidget(self._create_button_bar())

        right_widget = QWidget()
        right_widget.setLayout(right_column)
        right_widget.setMinimumWidth(340)
        right_widget.setMaximumWidth(500)
        main_layout.addWidget(right_widget)

        self.setLayout(main_layout)

    def _create_live_feed_section(self) -> QGroupBox:
        """Create the live camera feed display section with 4:3 aspect ratio."""
        group = QGroupBox("Live Camera Feed")
        layout = QVBoxLayout()
        layout.setSpacing(4)

        # Image display label - constrained to 4:3 aspect ratio
        # Using 320x240 as base size that scales up to fit available space
        self.live_image_label = QLabel("No image - Start live view from main window")
        self.live_image_label.setAlignment(Qt.AlignCenter)
        self.live_image_label.setMinimumSize(320, 240)  # 4:3 minimum
        self.live_image_label.setFixedSize(
            360, 270
        )  # 4:3 fixed size for compact layout
        self.live_image_label.setStyleSheet(
            "QLabel { background-color: black; color: gray; border: 1px solid #444; }"
        )
        self.live_image_label.setScaledContents(False)
        layout.addWidget(self.live_image_label, alignment=Qt.AlignCenter)

        # Status row
        status_layout = QHBoxLayout()
        self.live_status_label = QLabel("Status: Idle")
        self.live_status_label.setStyleSheet("color: #888; font-size: 9pt;")
        status_layout.addWidget(self.live_status_label)

        status_layout.addStretch()

        self.fps_label = QLabel("FPS: --")
        self.fps_label.setStyleSheet("color: #888; font-size: 9pt;")
        status_layout.addWidget(self.fps_label)

        layout.addLayout(status_layout)

        group.setLayout(layout)
        return group

    def _create_range_controls(self) -> QWidget:
        """Create Min-Max range control with dual-handle slider and editable spinboxes."""
        widget = QWidget()
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(4)

        # Row 1: Colormap + Auto checkbox
        row1 = QHBoxLayout()
        row1.setSpacing(6)

        row1.addWidget(QLabel("Display:"))
        self.colormap_combo = QComboBox()
        self.colormap_combo.addItems(
            ["Grayscale", "Hot", "Viridis", "Plasma", "Inferno"]
        )
        self.colormap_combo.setCurrentText("Grayscale")
        self.colormap_combo.currentTextChanged.connect(self._on_colormap_changed)
        self.colormap_combo.setMinimumWidth(100)
        row1.addWidget(self.colormap_combo)

        self.auto_scale_checkbox = QCheckBox("Auto")
        self.auto_scale_checkbox.setChecked(True)
        self.auto_scale_checkbox.stateChanged.connect(self._on_auto_scale_changed)
        row1.addWidget(self.auto_scale_checkbox)

        row1.addStretch()
        main_layout.addLayout(row1)

        # Row 2: Min spinbox + dual-handle range slider + Max spinbox
        row2 = QHBoxLayout()
        row2.setSpacing(4)

        # Min value spinbox (editable)
        self.min_intensity_spinbox = QSpinBox()
        self.min_intensity_spinbox.setRange(0, 65535)
        self.min_intensity_spinbox.setValue(0)
        self.min_intensity_spinbox.setMaximumWidth(70)
        self.min_intensity_spinbox.setEnabled(False)
        self.min_intensity_spinbox.valueChanged.connect(self._on_min_spinbox_changed)
        row2.addWidget(self.min_intensity_spinbox)

        # Dual-handle range slider (from superqt)
        self.range_slider = QRangeSlider(Qt.Horizontal)
        self.range_slider.setRange(0, 65535)
        self.range_slider.setValue((0, 65535))  # (min, max) tuple
        self.range_slider.setEnabled(False)
        self.range_slider.setToolTip("Drag handles to adjust contrast range")
        # Style the range slider handles to be visible
        self.range_slider.setStyleSheet("""
            QRangeSlider {
                qproperty-barColor: #2196F3;
            }
            QRangeSlider::handle {
                background: #1976D2;
                border: 2px solid #0D47A1;
                border-radius: 6px;
                width: 12px;
                height: 12px;
            }
            QRangeSlider::handle:hover {
                background: #1565C0;
            }
        """)
        self.range_slider.valueChanged.connect(self._on_range_slider_changed)
        row2.addWidget(self.range_slider, stretch=1)

        # Max value spinbox (editable)
        self.max_intensity_spinbox = QSpinBox()
        self.max_intensity_spinbox.setRange(0, 65535)
        self.max_intensity_spinbox.setValue(65535)
        self.max_intensity_spinbox.setMaximumWidth(70)
        self.max_intensity_spinbox.setEnabled(False)
        self.max_intensity_spinbox.valueChanged.connect(self._on_max_spinbox_changed)
        row2.addWidget(self.max_intensity_spinbox)

        main_layout.addLayout(row2)

        widget.setLayout(main_layout)
        widget.setStyleSheet("background-color: #f0f0f0; border-radius: 4px;")
        return widget

    def _create_illumination_section(self) -> QGroupBox:
        """Create illumination controls section with minimum width to prevent squishing."""
        group = QGroupBox("Illumination")

        # Use the existing LaserLEDControlPanel
        layout = QVBoxLayout()
        layout.setContentsMargins(4, 4, 4, 4)

        self.laser_led_panel = LaserLEDControlPanel(self.laser_led_controller)
        self.laser_led_panel.setMinimumWidth(320)  # Prevent squishing
        layout.addWidget(self.laser_led_panel)

        group.setLayout(layout)
        group.setMinimumWidth(340)  # Ensure group doesn't squish
        return group

    def _create_3d_view_section(self) -> QGroupBox:
        """Create 3D volume view section (placeholder for napari) - tall/vertical."""
        group = QGroupBox("3D Volume View")
        layout = QVBoxLayout()

        # Placeholder for napari viewer - tall layout for vertical sample chamber
        # Chamber dimensions: X ~11mm, Y ~20mm (vertical), Z ~13.5mm
        self.viewer_placeholder = QLabel("3D Napari Viewer\n(Will be integrated)")
        self.viewer_placeholder.setAlignment(Qt.AlignCenter)
        self.viewer_placeholder.setStyleSheet(
            "QLabel { background-color: #1a1a2e; color: #888; "
            "border: 2px dashed #444; font-size: 14pt; }"
        )
        self.viewer_placeholder.setMinimumSize(250, 450)  # Tall/vertical orientation
        self.viewer_placeholder.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding
        )
        layout.addWidget(self.viewer_placeholder)

        # Info row: Navigation help, Memory/Voxels stats, Zoom, Reset button
        info_row = QHBoxLayout()

        # Navigation help button (left side)
        self.nav_help_btn = QPushButton("?")
        self.nav_help_btn.setFixedSize(24, 24)
        self.nav_help_btn.setStyleSheet("""
            QPushButton {
                background-color: #555;
                color: white;
                border-radius: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #777; }
        """)
        self.nav_help_btn.setToolTip(
            "3D Navigation Controls:\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Left drag        → Rotate view\n"
            "Shift+Left drag  → Pan/translate\n"
            "Scroll wheel     → Zoom in/out\n"
            "Right drag       → Zoom in/out\n"
            "Double-click     → Zoom in 2x"
        )
        info_row.addWidget(self.nav_help_btn)

        info_row.addStretch()

        # Memory usage label
        self.memory_label = QLabel("Memory: -- MB")
        self.memory_label.setStyleSheet("color: #888; font-size: 9pt;")
        info_row.addWidget(self.memory_label)

        info_row.addSpacing(10)

        # Voxel count label
        self.voxel_label = QLabel("Voxels: --")
        self.voxel_label.setStyleSheet("color: #888; font-size: 9pt;")
        info_row.addWidget(self.voxel_label)

        info_row.addStretch()

        # Zoom display
        self.zoom_label = QLabel("Zoom: --")
        self.zoom_label.setStyleSheet("color: #888; font-size: 9pt;")
        info_row.addWidget(self.zoom_label)

        # Reset view button next to zoom
        self.reset_view_btn = QPushButton("⟲ Reset")
        self.reset_view_btn.setToolTip(
            "Reset camera view to defaults (orientation and zoom)"
        )
        self.reset_view_btn.setMaximumWidth(70)
        self.reset_view_btn.setStyleSheet("""
            QPushButton {
                font-size: 9pt;
                padding: 2px 6px;
                border: 1px solid #666;
                border-radius: 3px;
                background: #3a3a5a;
                color: #ccc;
            }
            QPushButton:hover {
                background: #4a4a7a;
                color: #fff;
            }
        """)
        self.reset_view_btn.clicked.connect(self._on_reset_zoom_clicked)
        info_row.addWidget(self.reset_view_btn)

        layout.addLayout(info_row)

        # Quality row: Fast Transform checkbox
        quality_row = QHBoxLayout()
        quality_row.addStretch()

        self.fast_transform_cb = QCheckBox("Fast Transform")
        self.fast_transform_cb.setChecked(True)
        self.fast_transform_cb.setToolTip(
            "Checked: Faster rendering (nearest-neighbor)\n"
            "Unchecked: Smoother rendering (linear interpolation)"
        )
        self.fast_transform_cb.toggled.connect(self._on_transform_quality_changed)
        quality_row.addWidget(self.fast_transform_cb)

        self.memory_efficient_cb = QCheckBox("Memory Efficient")
        self.memory_efficient_cb.setChecked(False)
        self.memory_efficient_cb.setToolTip(
            "Trade display precision for memory. Does two things:\n"
            "\n"
            "1. 8-bit display. The dense display volumes, the rotation cache "
            "and napari's copies are held at 8 bits instead of 16 — half the "
            "memory. Each channel is rescaled onto 0-255 so dim channels stay "
            "visible; hover readouts still report the original counts, "
            "quantised to one display step.\n"
            "\n"
            "2. Isotropic storage grid. Instead of a fixed 5 µm cube, the grid "
            "is snapped to the coarsest axis the data actually resolves. "
            "Light-sheet data is anisotropic, so a fine fixed grid stores "
            "detail only one axis has and pays for it in all three.\n"
            "\n"
            "Nothing saved to disk changes. The grid is chosen from the first "
            "tile of a run, so set this before collecting; toggling the 8-bit "
            "half is safe at any time and is reversible without recollecting."
        )
        self.memory_efficient_cb.toggled.connect(self._on_memory_efficient_changed)
        quality_row.addWidget(self.memory_efficient_cb)

        quality_row.addStretch()
        layout.addLayout(quality_row)

        group.setLayout(layout)
        group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        return group

    def _create_position_sliders(self) -> QGroupBox:
        """Create position control sliders for all axes."""
        self._position_sliders_title = "Position Sliders"
        group = QGroupBox(self._position_sliders_title)
        self._position_sliders_group = group
        layout = QVBoxLayout()
        layout.setSpacing(6)

        # Store slider references
        self.position_sliders: Dict[str, QSlider] = {}
        self.position_edits: Dict[str, QLineEdit] = {}

        # Create slider for each axis
        axes = [
            ("x", "X", "mm", 3),
            ("y", "Y", "mm", 3),
            ("z", "Z", "mm", 3),
            ("r", "R", "°", 2),
        ]

        for axis_id, axis_name, unit, decimals in axes:
            row = QHBoxLayout()
            row.setSpacing(8)

            # Get axis color (XYZ have colors, R doesn't)
            axis_color = AXIS_COLORS.get(axis_id, "#666666")

            # Axis label with color
            axis_label = QLabel(f"<b>{axis_name}:</b>")
            axis_label.setMinimumWidth(25)
            axis_label.setStyleSheet(f"color: {axis_color}; font-size: 11pt;")
            row.addWidget(axis_label)

            # Min value label
            min_label = QLabel("0.0")
            min_label.setStyleSheet("color: #666; font-size: 9pt;")
            min_label.setMinimumWidth(50)
            min_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.addWidget(min_label)

            # Slider with colored groove
            slider = QSlider(Qt.Horizontal)
            slider.setMinimum(0)
            slider.setMaximum(100000)  # Will be updated with real limits
            slider.setValue(50000)
            slider.setTickPosition(QSlider.TicksBelow)
            # Style the slider with axis color
            slider.setStyleSheet(f"""
                QSlider::groove:horizontal {{
                    border: 1px solid {axis_color};
                    height: 6px;
                    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                        stop:0 #333, stop:1 {axis_color});
                    margin: 2px 0;
                    border-radius: 3px;
                }}
                QSlider::handle:horizontal {{
                    background: {axis_color};
                    border: 1px solid #333;
                    width: 14px;
                    margin: -5px 0;
                    border-radius: 7px;
                }}
                QSlider::handle:horizontal:hover {{
                    background: white;
                    border: 2px solid {axis_color};
                }}
            """)
            slider.valueChanged.connect(
                lambda val, a=axis_id: self._on_position_slider_changed(a, val)
            )
            slider.sliderReleased.connect(
                lambda a=axis_id: self._on_position_slider_released(a)
            )
            self.position_sliders[axis_id] = slider
            row.addWidget(slider, stretch=1)

            # Max value label
            max_label = QLabel("100.0")
            max_label.setStyleSheet("color: #666; font-size: 9pt;")
            max_label.setMinimumWidth(50)
            row.addWidget(max_label)

            # Current value - editable field with validation
            value_edit = QLineEdit(f"50.000")
            value_edit.setStyleSheet(
                "background-color: #e3f2fd; padding: 4px; "
                "border: 1px solid #2196f3; border-radius: 3px; "
                "font-weight: bold; min-width: 70px; max-width: 80px;"
            )
            value_edit.setAlignment(Qt.AlignCenter)
            # Validator will be set when limits are known
            validator = QDoubleValidator(0.0, 100.0, decimals)
            validator.setNotation(QDoubleValidator.StandardNotation)
            value_edit.setValidator(validator)
            value_edit.editingFinished.connect(
                lambda a=axis_id: self._on_position_edit_finished(a)
            )
            self.position_edits[axis_id] = value_edit
            row.addWidget(value_edit)

            # Unit label
            unit_label = QLabel(unit)
            unit_label.setStyleSheet("font-weight: bold; min-width: 20px;")
            row.addWidget(unit_label)

            # Store min/max labels for later updates
            slider.setProperty("min_label", min_label)
            slider.setProperty("max_label", max_label)
            slider.setProperty("unit", unit)
            slider.setProperty("decimals", decimals)
            slider.setProperty("value_edit", value_edit)

            layout.addLayout(row)

            # Direction hint label for X, Y, Z (skip R). Per-microscope override
            # via stage_control.direction_hints in the (resolved) config; falls
            # back to the legacy strings (the X default depends on invert_x). A
            # scope whose stage axes read differently to the user (e.g. the ASLM
            # scope where X is the viewing/depth axis and Z points at the
            # right-side detector) supplies its own hints in its microscopes:
            # overlay so the slider descriptions match the rotated scene.
            if axis_id in ("x", "y", "z"):
                arrow = "\u2190\u2500\u2500\u2500\u2192"
                _hints = (self._config.get("stage_control", {}) or {}).get(
                    "direction_hints", {}
                ) or {}
                if axis_id == "x":
                    default_text = (
                        f"Left {arrow} Right"
                        if self._invert_x
                        else f"Right {arrow} Left"
                    )
                elif axis_id == "y":
                    default_text = f"Lower Sample {arrow} Raise Sample"
                else:
                    default_text = f"Toward Detector {arrow} Toward LED/Front"
                dir_label = QLabel(_hints.get(axis_id, default_text))
                dir_label.setStyleSheet(
                    f"color: {axis_color}; font-size: 8pt; font-style: italic;"
                )
                dir_label.setAlignment(Qt.AlignCenter)
                dir_row = QHBoxLayout()
                dir_row.setContentsMargins(0, 0, 0, 0)
                # Indent past axis label + min value (~83px)
                dir_row.addSpacing(83)
                dir_row.addWidget(dir_label, stretch=1)
                # Balance right side (max label + edit + unit ~150px)
                dir_row.addSpacing(150)
                layout.addLayout(dir_row)
                if axis_id == "x":
                    slider.setProperty("direction_label", dir_label)

        group.setLayout(layout)
        return group

    def _on_position_edit_finished(self, axis: str) -> None:
        """Handle position edit field value change (when user presses Enter or focus leaves)."""
        if axis not in self.position_edits:
            return

        edit = self.position_edits[axis]
        slider = self.position_sliders[axis]

        try:
            # Parse the entered value
            value_text = edit.text().strip()
            value = float(value_text)

            # Clamp to valid range
            min_val = slider.minimum() / self._slider_scale
            max_val = slider.maximum() / self._slider_scale
            clamped_value = max(min_val, min(max_val, value))

            # Update the edit field if value was clamped
            decimals = slider.property("decimals")
            if clamped_value != value:
                edit.setText(f"{clamped_value:.{decimals}f}")

            # Update slider (without triggering movement yet)
            slider.blockSignals(True)
            slider.setValue(int(clamped_value * self._slider_scale))
            slider.blockSignals(False)

            # Send movement command
            self._send_position_command(axis, clamped_value)

        except ValueError:
            # Invalid input - restore from slider
            current_value = slider.value() / self._slider_scale
            decimals = slider.property("decimals")
            edit.setText(f"{current_value:.{decimals}f}")

    def _create_plane_views_section(self) -> QWidget:
        """Create the three MIP plane views section with proportions based on stage dimensions.

        Stage dimensions: X ~11mm, Y ~20mm (vertical), Z ~13.5mm
        - XZ (Top-Down): ~square (11:13.5) - on top, X horizontal, Z vertical
        - XY (Front View): tall (11:20) - bottom left, X horizontal, Y vertical
        - YZ (Side View): tall (13.5:20) - bottom right, Z horizontal, Y vertical

        Borders are colored to match napari axis colors:
        - X: Cyan (#008B8B)
        - Y: Magenta (#8B008B)
        - Z: Yellow (#8B8B00)
        """
        widget = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(4)
        layout.setContentsMargins(0, 0, 0, 0)

        # Header row with checkbox and help button
        header_row = QHBoxLayout()
        self._move_data_to_focus_cb = QCheckBox("Move data to focus")
        self._move_data_to_focus_cb.setChecked(False)
        self._move_data_to_focus_cb.setToolTip(
            "Checked: double-click moves data so clicked feature reaches focal plane\n"
            "Unchecked: double-click moves stage directly to clicked coordinate"
        )
        header_row.addWidget(self._move_data_to_focus_cb)
        header_row.addStretch()
        plane_help_btn = QPushButton("?")
        plane_help_btn.setFixedSize(24, 24)
        plane_help_btn.setStyleSheet("""
            QPushButton {
                background-color: #555;
                color: white;
                border-radius: 12px;
                font-weight: bold;
            }
            QPushButton:hover { background-color: #777; }
        """)
        plane_help_btn.setToolTip(
            "2D MIP Plane View Controls:\n"
            "\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\u2501\n"
            "\n"
            "Overlay Markers:\n"
            "  \u25cb Yellow circle    \u2192 Objective focal point\n"
            "  + White cross      \u2192 Current stage position\n"
            "  \u2295 Orange crosshair \u2192 Move target (active)\n"
            "  \u2295 Purple crosshair \u2192 Move target (reached)\n"
            "  \u2508 Cyan dashed line \u2192 Focal plane (one per view)\n"
            "\n"
            "Mouse Controls:\n"
            "  Double-click \u2192 Move stage (2 axes)\n"
            "  Left drag    \u2192 Pan view\n"
            "  Scroll wheel \u2192 Zoom in/out\n"
            "\n"
            "Coordinate readout shown at top-right."
        )
        header_row.addWidget(plane_help_btn)
        layout.addLayout(header_row)

        # Get ranges from config
        # Y range is in chamber/visualization coordinates (0-14mm)
        stage_config = self._config.get("stage_control", {})
        x_range = tuple(stage_config.get("x_range_mm", [1.0, 12.31]))
        y_range = tuple(stage_config.get("y_range_mm", [0.0, 14.0]))
        z_range = tuple(stage_config.get("z_range_mm", [12.5, 26.0]))

        # XZ Plane (Top-Down) - X horizontal, Z vertical
        # X axis inverted to match 3D view (high X on left when invert_x is True)
        xz_group = QGroupBox("XZ Plane (Top-Down)")
        xz_layout = QVBoxLayout()
        xz_layout.setContentsMargins(4, 4, 4, 4)
        # Aspect ~11:13.5 ≈ 0.81, use 180x220
        self.xz_plane_viewer = SlicePlaneViewer(
            "xz",
            "x",
            "z",
            180,
            220,
            h_axis_inverted=self._invert_x,
            v_axis_inverted=False,
        )
        self.xz_plane_viewer.set_ranges(x_range, z_range)
        self.xz_plane_viewer.position_clicked.connect(
            lambda h, v: self._on_plane_click("xz", h, v)
        )
        xz_layout.addWidget(self.xz_plane_viewer, alignment=Qt.AlignCenter)
        xz_group.setLayout(xz_layout)
        layout.addWidget(xz_group)

        # Bottom row: XY and YZ side by side (both tall)
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(4)

        # XY Plane (Front View) - X horizontal, Y vertical
        xy_group = QGroupBox("XY Plane (Front)")
        xy_layout = QVBoxLayout()
        xy_layout.setContentsMargins(4, 4, 4, 4)
        # Aspect ~11:14 ≈ 0.79, use 130x240
        self.xy_plane_viewer = SlicePlaneViewer(
            "xy",
            "x",
            "y",
            130,
            240,
            h_axis_inverted=self._invert_x,
            v_axis_inverted=True,
        )
        self.xy_plane_viewer.set_ranges(x_range, y_range)
        self.xy_plane_viewer.position_clicked.connect(
            lambda h, v: self._on_plane_click("xy", h, v)
        )
        xy_layout.addWidget(self.xy_plane_viewer, alignment=Qt.AlignCenter)
        xy_group.setLayout(xy_layout)
        bottom_row.addWidget(xy_group)

        # YZ Plane (Side View) - Z horizontal, Y vertical
        yz_group = QGroupBox("YZ Plane (Side)")
        yz_layout = QVBoxLayout()
        yz_layout.setContentsMargins(4, 4, 4, 4)
        # Aspect ~13.5:14 ≈ 0.96, use 160x240
        self.yz_plane_viewer = SlicePlaneViewer(
            "yz", "z", "y", 160, 240, h_axis_inverted=False, v_axis_inverted=True
        )
        self.yz_plane_viewer.set_ranges(z_range, y_range)
        self.yz_plane_viewer.position_clicked.connect(
            lambda h, v: self._on_plane_click("yz", h, v)
        )
        yz_layout.addWidget(self.yz_plane_viewer, alignment=Qt.AlignCenter)
        yz_group.setLayout(yz_layout)
        bottom_row.addWidget(yz_group)

        layout.addLayout(bottom_row)

        widget.setLayout(layout)
        return widget

    def _create_channel_controls(self) -> QGroupBox:
        """Create channel visibility and contrast controls with Left/Right side groups."""
        # Initialize grayscale state before any checkbox signals can fire
        self._grayscale_mode = False
        self._link_sides = False
        self._saved_colormaps: Dict[int, str] = {}
        self._saved_visibility: Dict[int, bool] = {}

        group = QGroupBox("Viewer Channels")
        layout = QVBoxLayout()
        layout.setSpacing(2)
        layout.setContentsMargins(6, 6, 6, 6)

        # Get channel names from visualization config (wavelengths)
        channels_config = self._config.get("channels", [])
        default_channel_info = [
            {"name": "405nm", "color": "#9370DB"},
            {"name": "488nm", "color": "#00CED1"},
            {"name": "561nm", "color": "#32CD32"},
            {"name": "640nm", "color": "#DC143C"},
            {"name": "405nm R", "color": "#9370DB"},
            {"name": "488nm R", "color": "#00CED1"},
            {"name": "561nm R", "color": "#32CD32"},
            {"name": "640nm R", "color": "#DC143C"},
        ]

        # Store widget references
        self.channel_checkboxes: Dict[int, QCheckBox] = {}
        self.channel_contrast_sliders: Dict[int, QRangeSlider] = {}
        self.channel_min_spins: Dict[int, QSpinBox] = {}
        self.channel_max_spins: Dict[int, QSpinBox] = {}

        # Left Side group (channels 0-3) — always visible
        self._left_side_group = QGroupBox("Left Side")
        left_group = self._left_side_group
        left_group.setToolTip(
            "Channels 0-3: left illumination path.\n"
            "Data from left-only or dual-side acquisitions appears here."
        )
        left_layout = QVBoxLayout()
        left_layout.setSpacing(2)
        left_layout.setContentsMargins(4, 4, 4, 4)
        for i in range(min(4, self._num_channels)):
            left_layout.addLayout(
                self._create_channel_row(i, channels_config, default_channel_info)
            )
        left_group.setLayout(left_layout)
        layout.addWidget(left_group)

        # Right Side group (channels 4-7) — collapsible, collapsed by default
        if self._num_channels > 4:
            self._right_side_group = QGroupBox("Right Side")
            self._right_side_group.setToolTip(
                "Channels 4-7: right illumination path.\n"
                "Expands automatically when right-side data is loaded.\n"
                "Check the box to show/hide these channels."
            )
            self._right_side_group.setCheckable(True)
            self._right_side_group.setChecked(False)
            right_layout = QVBoxLayout()
            right_layout.setSpacing(2)
            right_layout.setContentsMargins(4, 4, 4, 4)
            # Right-side lasers are channels 4-7 only — channel 8 (LED)
            # lives in its own group below.
            for i in range(4, min(8, self._num_channels)):
                right_layout.addLayout(
                    self._create_channel_row(i, channels_config, default_channel_info)
                )
            self._right_side_group.setLayout(right_layout)
            self._right_side_group.toggled.connect(self._on_right_side_toggled)
            layout.addWidget(self._right_side_group)

        # LED / Brightfield group (channel 8) — separate from the laser
        # side groups because it's a different modality and has no
        # left/right pairing. Collapsed by default; expanded by
        # _update_channel_availability when LED data arrives.
        if self._num_channels > 8:
            self._led_group = QGroupBox("LED / Brightfield")
            self._led_group.setToolTip(
                "Channel 8: LED / brightfield.\n"
                "Populated by 'Populate from Live' when no laser is on.\n"
                "Uses its own contrast controls, independent of the\n"
                "405nm fluorescence channel."
            )
            self._led_group.setCheckable(True)
            self._led_group.setChecked(False)
            led_layout = QVBoxLayout()
            led_layout.setSpacing(2)
            led_layout.setContentsMargins(4, 4, 4, 4)
            for i in range(8, self._num_channels):
                led_layout.addLayout(
                    self._create_channel_row(i, channels_config, default_channel_info)
                )
            self._led_group.setLayout(led_layout)
            self._led_group.toggled.connect(self._on_led_group_toggled)
            layout.addWidget(self._led_group)

        # Auto Contrast button + Grayscale + Link Sides row
        btn_row = QHBoxLayout()
        auto_contrast_btn = QPushButton("Auto Contrast")
        auto_contrast_btn.setToolTip(
            "Calculate contrast from actual data (5th-99.9th percentile)"
        )
        auto_contrast_btn.clicked.connect(self._auto_contrast_channels)
        btn_row.addWidget(auto_contrast_btn)

        self._grayscale_cb = QCheckBox("Grayscale")
        self._grayscale_cb.setToolTip("View one channel at a time in grayscale")
        self._grayscale_cb.toggled.connect(self._on_grayscale_toggled)
        btn_row.addWidget(self._grayscale_cb)

        self._link_sides_cb = QCheckBox("Link Sides")
        self._link_sides_cb.setToolTip(
            "Control both illumination sides with a single set of controls"
        )
        self._link_sides_cb.toggled.connect(self._on_link_sides_toggled)
        self._link_sides = False
        btn_row.addWidget(self._link_sides_cb)

        layout.addLayout(btn_row)

        group.setLayout(layout)
        return group

    def _create_channel_row(
        self, i: int, channels_config: list, default_channel_info: list
    ) -> QHBoxLayout:
        """Create a single channel control row (checkbox + contrast slider + spinboxes)."""
        # Get channel config or use default
        if i < len(channels_config):
            ch_config = channels_config[i]
            name = ch_config.get(
                "name",
                (
                    default_channel_info[i]["name"]
                    if i < len(default_channel_info)
                    else f"Ch {i}"
                ),
            )
            if "(" in name:
                name = name.split("(")[0].strip()
        else:
            name = (
                default_channel_info[i]["name"]
                if i < len(default_channel_info)
                else f"Ch {i}"
            )

        # Get colormap color for the channel
        colormap = (
            channels_config[i].get("default_colormap", "gray")
            if i < len(channels_config)
            else "gray"
        )
        colormap_colors = {
            "blue": "#9370DB",
            "green": "#32CD32",
            "red": "#DC143C",
            "magenta": "#FF00FF",
            "cyan": "#00CED1",
            "gray": "#808080",
        }
        color = colormap_colors.get(colormap, "#808080")

        row_layout = QHBoxLayout()
        row_layout.setSpacing(4)

        # Visibility checkbox with wavelength name
        checkbox = QCheckBox(name)
        checkbox.setChecked(self._channel_states.get(i, {}).get("visible", True))
        checkbox.setStyleSheet(f"QCheckBox {{ color: {color}; font-weight: bold; }}")
        checkbox.stateChanged.connect(
            lambda state, ch=i: self._on_channel_visibility_changed(ch, state)
        )
        checkbox.setMinimumWidth(70)
        self.channel_checkboxes[i] = checkbox
        row_layout.addWidget(checkbox)

        # Dual-handle contrast range slider
        slider = QRangeSlider(Qt.Horizontal)
        slider.setRange(0, 500)
        min_val = min(self._channel_states.get(i, {}).get("contrast_min", 0), 500)
        max_val = min(self._channel_states.get(i, {}).get("contrast_max", 500), 500)
        slider.setValue((min_val, max_val))
        slider.setToolTip(f"Adjust contrast range for {name}")
        slider.setStyleSheet("""
            QRangeSlider {
                qproperty-barColor: #2196F3;
            }
            QRangeSlider::handle {
                background: #1976D2;
                border: 2px solid #0D47A1;
                border-radius: 6px;
                width: 12px;
                height: 12px;
            }
            QRangeSlider::handle:hover {
                background: #1565C0;
            }
        """)
        slider.valueChanged.connect(
            lambda val, ch=i: self._on_channel_contrast_changed(ch, val)
        )
        self.channel_contrast_sliders[i] = slider

        # Min/max value spinboxes flanking the slider
        min_spin = QSpinBox()
        min_spin.setRange(0, 65535)
        min_spin.setValue(min_val)
        min_spin.setFixedWidth(55)
        min_spin.setStyleSheet("color: #888; font-size: 9pt;")
        min_spin.valueChanged.connect(
            lambda val, ch=i: self._on_channel_contrast_spin_changed(ch, True)
        )
        self.channel_min_spins[i] = min_spin

        max_spin = QSpinBox()
        max_spin.setRange(0, 65535)
        max_spin.setValue(max_val)
        max_spin.setFixedWidth(55)
        max_spin.setStyleSheet("color: #888; font-size: 9pt;")
        max_spin.valueChanged.connect(
            lambda val, ch=i: self._on_channel_contrast_spin_changed(ch, False)
        )
        self.channel_max_spins[i] = max_spin

        row_layout.addWidget(min_spin)
        row_layout.addWidget(slider, stretch=1)
        row_layout.addWidget(max_spin)

        # Start channels disabled until data arrives
        checkbox.setEnabled(False)
        checkbox.setChecked(False)
        checkbox.setToolTip(
            f"{name} channel — No data loaded.\n"
            "This channel will activate automatically when 3D volume data is received."
        )
        slider.setEnabled(False)
        min_spin.setEnabled(False)
        max_spin.setEnabled(False)

        return row_layout

    def _create_workflow_progress(self) -> QWidget:
        """Create workflow progress bar (placeholder - not connected)."""
        widget = QWidget()
        layout = QHBoxLayout()
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)

        # Status label
        self.workflow_status_label = QLabel("Workflow: Not Running")
        self.workflow_status_label.setStyleSheet("font-weight: bold;")
        self.workflow_status_label.setMinimumWidth(350)
        layout.addWidget(self.workflow_status_label)

        # Progress bar
        self.workflow_progress_bar = QProgressBar()
        self.workflow_progress_bar.setRange(0, 100)
        self.workflow_progress_bar.setValue(0)
        self.workflow_progress_bar.setTextVisible(True)
        self.workflow_progress_bar.setFormat("%p%")
        layout.addWidget(self.workflow_progress_bar, stretch=1)

        # Time remaining — set by callers via update_workflow_progress
        # (throttled there to reduce flicker).
        # Width sized to fit "MM:SS remaining (Done at ~HH:MM)".
        self.time_remaining_label = QLabel("--:--")
        self.time_remaining_label.setStyleSheet("color: #666;")
        self.time_remaining_label.setMinimumWidth(240)
        self.time_remaining_label.setToolTip(
            "Estimated time remaining and projected completion clock time. "
            "Refines as more progress is observed."
        )
        layout.addWidget(self.time_remaining_label)

        widget.setLayout(layout)
        widget.setStyleSheet(
            f"background-color: {WARNING_BG}; border: 1px solid #ffc107; border-radius: 4px;"
        )
        return widget

    def _create_button_bar(self) -> QWidget:
        """Create dialog launcher button bar with data collection controls."""
        widget = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(4)
        layout.setContentsMargins(0, 4, 0, 4)

        # Row 1: Data collection buttons (most important - prominent styling)
        data_row = QHBoxLayout()
        data_row.setSpacing(8)

        # Populate from Live View toggle button
        self.populate_btn = QPushButton("Populate from Live")
        self.populate_btn.setCheckable(True)
        self.populate_btn.setToolTip(
            "Capture frames from Live View and accumulate into 3D volume"
        )
        self.populate_btn.clicked.connect(self._on_populate_toggled)
        self.populate_btn.setStyleSheet(
            "QPushButton { background-color: #4CAF50; color: white; font-weight: bold;"
            " font-size: 9pt; padding: 8px 10px; }"
            "QPushButton:checked { background-color: #f44336; }"
            "QPushButton:hover { background-color: #45a049; }"
            "QPushButton:checked:hover { background-color: #da190b; }"
        )
        # The label was rendering as "opulate from Liv": 16px of padding each
        # side plus a bold face pushed the text wider than the row would grant,
        # and a QPushButton clips rather than eliding, so it lost a character
        # off BOTH ends with no ellipsis to hint that anything was missing.
        # Narrower padding and 9pt buy the room; this floor guarantees it,
        # because the row can otherwise squeeze a button below its own
        # sizeHint. Measured on the widest label it will ever hold — it swaps
        # to "Stop Populating" while running, so sizing for the initial text
        # alone would clip the other state.
        _fm = self.populate_btn.fontMetrics()
        _widest = max(
            _fm.horizontalAdvance("Populate from Live"),
            _fm.horizontalAdvance("Stop Populating"),
        )
        self.populate_btn.setMinimumWidth(_widest + 28)  # 2x10px padding + border
        data_row.addWidget(self.populate_btn)

        # Clear Data button
        self.clear_data_btn = QPushButton("Clear Data")
        self.clear_data_btn.setToolTip("Clear all accumulated 3D volume data")
        self.clear_data_btn.clicked.connect(self._on_clear_data_clicked)
        self.clear_data_btn.setStyleSheet(
            "QPushButton { background-color: #ff9800; color: white; font-weight: bold; padding: 8px 16px; }"
            "QPushButton:hover { background-color: #f57c00; }"
        )
        data_row.addWidget(self.clear_data_btn)

        # Fusion mode selector
        fusion_label = QLabel("Fusion:")
        fusion_label.setStyleSheet("font-size: 9pt; color: #888;")
        self._fusion_combo = QComboBox()
        self._fusion_combo.addItems(["Maximum", "Average", "Latest", "Additive"])
        self._fusion_combo.setToolTip(
            "How overlapping voxels are merged (affects new data only).\n"
            "Maximum: keep brightest value (default, good for fluorescence)\n"
            "Average: running mean of all values\n"
            "Latest: most recent value overwrites previous\n"
            "Additive: sum all contributions"
        )
        self._fusion_combo.setFixedWidth(100)
        self._fusion_combo.currentTextChanged.connect(self._on_fusion_mode_changed)
        data_row.addWidget(fusion_label)
        data_row.addWidget(self._fusion_combo)

        data_row.addStretch()
        layout.addLayout(data_row)

        # Row 2: Navigation buttons
        nav_row = QHBoxLayout()
        nav_row.setSpacing(8)

        # Saved Positions button
        self.saved_positions_btn = QPushButton("Saved Positions")
        self.saved_positions_btn.clicked.connect(self._on_saved_positions_clicked)
        nav_row.addWidget(self.saved_positions_btn)

        # Export Data button
        self.export_data_btn = QPushButton("Export Data")
        self.export_data_btn.clicked.connect(self._on_export_data_clicked)
        nav_row.addWidget(self.export_data_btn)

        # Session (temporary viewer data) — Save/Load shown together as a
        # visually distinct pair, with a (?) note clarifying that these persist
        # whatever is currently loaded in the 3D viewer (e.g. tiles from an
        # Overview run), NOT the raw acquisition the microscope writes to disk.
        session_frame = QFrame()
        session_frame.setObjectName("sessionGroup")
        session_frame.setStyleSheet(
            "QFrame#sessionGroup { border: 1px solid #7E9CC0; border-radius: 4px; "
            "background-color: rgba(126, 156, 192, 0.12); }"
        )
        session_box = QHBoxLayout(session_frame)
        session_box.setContentsMargins(8, 3, 8, 3)
        session_box.setSpacing(6)

        session_label = QLabel("Session")
        session_label.setStyleSheet("font-weight: bold;")
        session_box.addWidget(session_label)

        _session_btn_style = (
            "QPushButton { background-color: #5C6BC0; color: white; "
            "padding: 4px 10px; border-radius: 3px; }"
            "QPushButton:hover { background-color: #3F51B5; }"
        )

        self.save_session_btn = QPushButton("Save")
        self.save_session_btn.setStyleSheet(_session_btn_style)
        self.save_session_btn.setToolTip(
            "Save the data currently loaded in the 3D viewer to an OME-Zarr session"
        )
        self.save_session_btn.clicked.connect(self._on_save_session_clicked)
        session_box.addWidget(self.save_session_btn)

        self.load_session_btn = QPushButton("Load")
        self.load_session_btn.setStyleSheet(_session_btn_style)
        self.load_session_btn.setToolTip("Load a previously saved OME-Zarr session")
        self.load_session_btn.clicked.connect(self._on_load_session_clicked)
        session_box.addWidget(self.load_session_btn)

        session_help = QLabel("(?)")
        session_help.setStyleSheet("color: #1976D2; font-weight: bold;")
        session_help.setCursor(Qt.WhatsThisCursor)
        session_help.setToolTip(
            "Session Save/Load is for temporary data loaded into the viewer — for "
            "example tiles from an Overview run, or data you've opened for "
            "inspection. It saves and restores the viewer's contents as an "
            "OME-Zarr session, separate from the raw acquisition the microscope "
            "writes to disk."
        )
        session_box.addWidget(session_help)

        nav_row.addWidget(session_frame)

        nav_row.addStretch()
        layout.addLayout(nav_row)

        # Row 3: Load & Settings buttons
        perf_row = QHBoxLayout()
        perf_row.setSpacing(8)

        # Load TIFF button (load .tif/.zarr/.npy into viewer)
        self.load_test_data_btn = QPushButton("Load TIFF")
        self.load_test_data_btn.setToolTip("Load .tif, .zarr, or .npy data into viewer")
        self.load_test_data_btn.clicked.connect(self._on_load_test_data_clicked)
        perf_row.addWidget(self.load_test_data_btn)

        # Load Raw Data from Disk button
        self.load_tiles_btn = QPushButton("Load Raw Data")
        self.load_tiles_btn.setToolTip(
            "Load raw tiled acquisition data from disk for diagnostic comparison"
        )
        self.load_tiles_btn.clicked.connect(self._on_load_tiles_from_disk_clicked)
        perf_row.addWidget(self.load_tiles_btn)

        # Load Stitched button
        self.load_stitched_btn = QPushButton("Load Stitched")
        self.load_stitched_btn.setToolTip(
            "Load stitched OME-Zarr output at correct world position"
        )
        self.load_stitched_btn.clicked.connect(self._on_load_stitched_clicked)
        perf_row.addWidget(self.load_stitched_btn)

        # Settings button
        self.settings_btn = QPushButton("Settings")
        self.settings_btn.setToolTip("Open application settings dialog")
        self.settings_btn.clicked.connect(self._on_settings_clicked)
        self.settings_btn.setStyleSheet(
            "QPushButton { background-color: #607D8B; color: white; }"
            "QPushButton:hover { background-color: #455A64; }"
        )
        perf_row.addWidget(self.settings_btn)

        perf_row.addStretch()
        layout.addLayout(perf_row)

        widget.setLayout(layout)
        return widget

    def _connect_signals(self) -> None:
        """Connect controller signals."""
        # Camera signals
        if self.camera_controller:
            self.camera_controller.new_image.connect(self._on_frame_received)
            self.camera_controller.state_changed.connect(self._on_camera_state_changed)

            # Connect tile Z-stack frame signal for Sample View integration
            if hasattr(self.camera_controller, "tile_zstack_frame"):
                self.camera_controller.tile_zstack_frame.connect(
                    self._on_tile_zstack_frame
                )
                self.logger.info(
                    "Connected tile Z-stack frame signal for Sample View integration"
                )

        # Movement signals
        if self.movement_controller:
            self.movement_controller.position_changed.connect(self._on_position_changed)
            # Gray out position controls while the stage is moving so the user
            # can't queue commands that would be ignored (and snap the slider
            # back). motion_started/stopped carry the axis name; we ignore it.
            self.movement_controller.motion_started.connect(
                self._on_stage_motion_started
            )
            self.movement_controller.motion_stopped.connect(
                self._on_stage_motion_stopped
            )

        # Image Controls / Live View Settings window -> live display transforms.
        # The same window also drives the standalone CameraLiveViewer; Qt allows
        # a signal to fan out to multiple receivers, so both stay in sync.
        if self.image_controls_window:
            icw = self.image_controls_window
            icw.rotation_changed.connect(self.set_rotation)
            icw.flip_horizontal_changed.connect(self.set_flip_horizontal)
            icw.flip_vertical_changed.connect(self.set_flip_vertical)
            icw.colormap_changed.connect(self.set_colormap)
            icw.crosshair_changed.connect(self.set_crosshair)
            icw.auto_scale_changed.connect(self.set_auto_scale)
            icw.intensity_range_changed.connect(self.set_intensity_range)
            self.logger.info("Connected Image Controls window to Sample View live feed")

        self.logger.info("SampleView signals connected")

    def _init_stage_limits(self) -> None:
        """Initialize stage limits from movement controller and set current positions."""
        if not self.movement_controller:
            return

        try:
            self._stage_limits = self.movement_controller.get_stage_limits()

            # Update sliders with actual limits
            for axis_id in ["x", "y", "z", "r"]:
                if axis_id in self._stage_limits and axis_id in self.position_sliders:
                    limits = self._stage_limits[axis_id]
                    slider = self.position_sliders[axis_id]

                    min_val = limits["min"]
                    max_val = limits["max"]

                    # Update slider range (scaled to integers)
                    slider.setMinimum(int(min_val * self._slider_scale))
                    slider.setMaximum(int(max_val * self._slider_scale))

                    # Update edit field validator with actual limits
                    if axis_id in self.position_edits:
                        edit = self.position_edits[axis_id]
                        validator = edit.validator()
                        if validator:
                            validator.setRange(min_val, max_val, validator.decimals())

                    # Update min/max labels
                    min_label = slider.property("min_label")
                    max_label = slider.property("max_label")
                    decimals = slider.property("decimals")

                    # For X axis: if inverted, swap the displayed labels (high on left, low on right)
                    if axis_id == "x" and self._invert_x:
                        # Inverted: show max on left, min on right
                        if min_label:
                            min_label.setText(f"{max_val:.{decimals}f}")
                        if max_label:
                            max_label.setText(f"{min_val:.{decimals}f}")
                        # Mark slider as inverted for value display
                        slider.setProperty("inverted", True)
                        slider.setInvertedAppearance(True)
                        dir_label = slider.property("direction_label")
                        if dir_label:
                            dir_label.setText(
                                "Left \u2190\u2500\u2500\u2500\u2192 Right"
                            )
                    else:
                        # Normal: show min on left, max on right
                        if min_label:
                            min_label.setText(f"{min_val:.{decimals}f}")
                        if max_label:
                            max_label.setText(f"{max_val:.{decimals}f}")
                        slider.setProperty("inverted", False)
                        if axis_id == "x":
                            dir_label = slider.property("direction_label")
                            if dir_label:
                                dir_label.setText(
                                    "Right \u2190\u2500\u2500\u2500\u2192 Left"
                                )

            self.logger.info(f"Stage limits initialized (X inverted: {self._invert_x})")

            # Query and set CURRENT stage position (critical for safety!)
            self._load_current_positions()

        except Exception as e:
            self.logger.error(f"Error initializing stage limits: {e}")

    def _load_current_positions(self) -> None:
        """Load current stage positions from movement controller and update sliders.

        This is critical for safety - sliders must reflect actual stage position,
        not default values that could cause dangerous movements.
        """
        if not self.movement_controller:
            self.logger.warning(
                "No movement controller - cannot load current positions"
            )
            return

        try:
            # Get current position from controller (returns Position object)
            current_pos = self.movement_controller.get_position()

            if current_pos is None:
                self.logger.warning(
                    "Could not retrieve current position from controller"
                )
                return

            # Extract positions (current_pos is a Position object when axis=None)
            positions = {
                "x": current_pos.x,
                "y": current_pos.y,
                "z": current_pos.z,
                "r": current_pos.r,
            }

            self.logger.info(
                f"Loading current positions: X={positions['x']:.3f}, "
                f"Y={positions['y']:.3f}, Z={positions['z']:.3f}, R={positions['r']:.2f}"
            )

            # Skip overwrite if controller returned all-zeros (disconnected/no data).
            # Keep the center-of-range defaults so the viewer looks sensible.
            if all(v == 0 for v in positions.values()):
                self.logger.info(
                    "Position is all zeros (not connected) — keeping default"
                )
                return

            # Update internal position tracking (critical for 3D viewer and transforms!)
            self.last_stage_position = positions.copy()
            self.current_rotation["ry"] = positions["r"]
            self.logger.info(
                f"Updated last_stage_position and current_rotation from hardware"
            )

            # Update each slider to current position
            for axis_id, value in positions.items():
                if axis_id in self.position_sliders and value is not None:
                    slider = self.position_sliders[axis_id]
                    edit = self.position_edits[axis_id]

                    # Block signals to prevent triggering movement commands
                    slider.blockSignals(True)
                    slider.setValue(int(value * self._slider_scale))
                    slider.blockSignals(False)

                    # Update value edit field (unit is now a separate label)
                    decimals = slider.property("decimals")
                    edit.blockSignals(True)
                    edit.setText(f"{value:.{decimals}f}")
                    edit.blockSignals(False)

            self.logger.info("Slider positions initialized from current stage position")

        except Exception as e:
            self.logger.error(f"Error loading current positions: {e}")
            import traceback

            traceback.print_exc()

    # ========== Slot Handlers ==========

    @pyqtSlot(object, object)
    def _on_frame_received(self, image: np.ndarray, header) -> None:
        """Handle received camera frame."""
        self._current_image = image
        self._update_live_display()

    def _update_live_display(self) -> None:
        """Update the live image display.

        Applies the transformation pipeline in order:
        flip -> rotation -> intensity scaling -> colormap -> crosshair.
        These are driven by the inline range controls and by the Live View
        Settings (Image Controls) window.
        """
        if self._current_image is None:
            return

        try:
            from py2flamingo.utils.image_processing import draw_center_crosshair
            from py2flamingo.utils.image_transforms import apply_named_colormap

            image = self._current_image

            # 1. Geometry: flips then rotation (matches CameraLiveViewer order).
            #    Histogram is unchanged by these, so intensity scaling is unaffected.
            transformed = image
            if self._flip_horizontal:
                transformed = np.fliplr(transformed)
            if self._flip_vertical:
                transformed = np.flipud(transformed)
            if self._rotation == 90:
                transformed = np.rot90(transformed, k=1)
            elif self._rotation == 180:
                transformed = np.rot90(transformed, k=2)
            elif self._rotation == 270:
                transformed = np.rot90(transformed, k=3)

            # 2. Intensity scaling
            if self._auto_scale:
                # Use stabilized auto-contrast (adjusts at most once per interval)
                img_min = 0  # Always use 0 as min for consistency
                img_max = self._calculate_auto_contrast(transformed)
                # Reflect the live auto-computed range in the (disabled) min/max
                # spinboxes and slider so the user can see the values Auto is
                # using, and where they land if they switch to manual.
                self._sync_contrast_widgets(img_min, img_max)
            else:
                img_min = self._intensity_min
                img_max = self._intensity_max

            # Normalize to 0-255
            if img_max > img_min:
                normalized = (
                    (
                        (transformed.astype(np.float32) - img_min)
                        / (img_max - img_min)
                        * 255
                    )
                    .clip(0, 255)
                    .astype(np.uint8)
                )
            else:
                normalized = np.zeros_like(transformed, dtype=np.uint8)

            # 3. Colormap (grayscale -> RGB) and convert to QImage
            if self._colormap and self._colormap != "Grayscale":
                rgb = apply_named_colormap(normalized, self._colormap)
                rgb = np.ascontiguousarray(rgb)
                height, width, _ = rgb.shape
                qimage = QImage(
                    rgb.data, width, height, width * 3, QImage.Format_RGB888
                )
            else:
                normalized = np.ascontiguousarray(normalized)
                height, width = normalized.shape
                qimage = QImage(
                    normalized.data,
                    width,
                    height,
                    width,
                    QImage.Format_Grayscale8,
                )

            # 4. Crosshair overlay
            if self._show_crosshair:
                qimage = draw_center_crosshair(qimage)

            # Scale to fit label while maintaining aspect ratio
            pixmap = QPixmap.fromImage(qimage)
            scaled_pixmap = pixmap.scaled(
                self.live_image_label.size(),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            self.live_image_label.setPixmap(scaled_pixmap)

        except Exception as e:
            self.logger.error(f"Error updating live display: {e}")

    def _calculate_auto_contrast(self, image: np.ndarray) -> int:
        """Calculate auto-contrast max value with stabilization.

        Uses a percentage-based algorithm that only adjusts once per interval:
        - If image max is much lower than current max: jump directly to data-based value
        - If >20% pixels are saturated (>=95% of current max): raise max to 95% of top 5% mean
        - If <5% pixels are above 70% of current max: lower max by 10%
        - Otherwise: keep current max (stable)

        Args:
            image: The current camera frame

        Returns:
            The contrast max value to use for display
        """
        current_time = time.time()
        time_since_last = current_time - self._last_contrast_adjustment

        # Only recalculate if enough time has passed
        if time_since_last < self._auto_contrast_interval:
            return self._auto_contrast_max

        # Calculate pixel statistics
        total_pixels = image.size
        current_max = self._auto_contrast_max

        # Quick check: if image is very dark compared to current_max, jump directly
        # This handles the case where we start at 65535 but sample is dim
        image_actual_max = int(np.max(image))
        if (
            image_actual_max < current_max * 0.1
        ):  # Actual max is less than 10% of display max
            # Image is very dark - set max based on actual data
            # Use 99th percentile for robustness against hot pixels
            p99 = np.percentile(image, 99)
            new_max = int(p99 / 0.85)  # Set so 99th percentile is at 85% brightness
            new_max = max(100, min(65535, new_max))  # Clamp to reasonable range

            if new_max < current_max * 0.5:  # Only jump if it's a significant change
                self.logger.info(
                    f"Auto-contrast: quick adjustment {current_max} -> {new_max} "
                    f"(image max={image_actual_max}, p99={p99:.0f})"
                )
                self._auto_contrast_max = new_max
                self._last_contrast_adjustment = current_time
                return self._auto_contrast_max

        # Count saturated pixels (>= 95% of current max)
        saturation_level = current_max * self._saturation_percentile
        saturated_count = np.sum(image >= saturation_level)
        saturated_ratio = saturated_count / total_pixels

        if saturated_ratio > self._saturation_threshold:
            # Too many saturated pixels - raise max to 95% of top 5% mean
            # This allows large jumps when transitioning to heavily stained areas
            top_5_percent_count = max(1, int(total_pixels * 0.05))
            # Use partition for efficiency (faster than full sort)
            top_values = np.partition(image.ravel(), -top_5_percent_count)[
                -top_5_percent_count:
            ]
            top_5_mean = np.mean(top_values)
            new_max = int(top_5_mean / 0.95)  # Set so top 5% mean is at 95%
            new_max = min(65535, max(1000, new_max))  # Clamp to reasonable range

            if new_max != self._auto_contrast_max:
                self.logger.debug(
                    f"Auto-contrast: raising max {self._auto_contrast_max} -> {new_max} "
                    f"(saturated: {saturated_ratio:.1%}, top 5% mean: {top_5_mean:.0f})"
                )
                self._auto_contrast_max = new_max
                self._last_contrast_adjustment = current_time
        else:
            # Check if we should lower the max (image is too dark)
            brightness_level = current_max * self._brightness_reference
            bright_count = np.sum(image > brightness_level)
            bright_ratio = bright_count / total_pixels

            if bright_ratio < self._low_brightness_threshold:
                # Too few bright pixels - lower max by 10%
                new_max = int(current_max * 0.90)
                new_max = max(1000, new_max)  # Don't go below 1000

                if new_max != self._auto_contrast_max:
                    self.logger.debug(
                        f"Auto-contrast: lowering max {self._auto_contrast_max} -> {new_max} "
                        f"(bright pixels: {bright_ratio:.1%})"
                    )
                    self._auto_contrast_max = new_max
                    self._last_contrast_adjustment = current_time

        return self._auto_contrast_max

    @pyqtSlot(object)
    def _on_camera_state_changed(self, state) -> None:
        """Handle camera state change.

        Updates both the status label and the live view button to reflect
        the actual camera state. This ensures the GUI stays in sync when
        the camera is controlled externally (e.g., by workflows).
        """
        state_names = {0: "Idle", 1: "Starting", 2: "Running", 3: "Stopping"}
        state_name = state_names.get(
            state.value if hasattr(state, "value") else state, "Unknown"
        )
        self.live_status_label.setText(f"Status: {state_name}")

        # Also update the live view button to match actual camera state
        self._update_live_view_state()

    @pyqtSlot(float, float, float, float)
    def _on_position_changed(self, x: float, y: float, z: float, r: float) -> None:
        """Handle position change from movement controller."""
        self.logger.debug(
            f"Position changed signal received: X={x:.3f}, Y={y:.3f}, Z={z:.3f}, R={r:.1f}"
        )
        positions = {"x": x, "y": y, "z": z, "r": r}

        for axis_id, value in positions.items():
            if axis_id in self.position_sliders:
                slider = self.position_sliders[axis_id]
                edit = self.position_edits[axis_id]

                # Block signals to prevent feedback loop
                slider.blockSignals(True)
                slider.setValue(int(value * self._slider_scale))
                slider.blockSignals(False)

                # Update value edit field
                decimals = slider.property("decimals")
                edit.blockSignals(True)
                edit.setText(f"{value:.{decimals}f}")
                edit.blockSignals(False)

        # Queue 3D visualization update (throttled to 20 FPS max)
        self._pending_stage_update = {"x": x, "y": y, "z": z, "r": r}
        if not self._stage_update_timer.isActive():
            self._stage_update_timer.start()

        # Update plane view overlays with current position
        self._update_plane_overlays()

        # Mark target markers as stale when stage reaches target position
        self._check_and_mark_targets_stale(x, y, z)

    def _on_position_slider_changed(self, axis: str, value: int) -> None:
        """Handle position slider value change (during drag)."""
        if axis in self.position_sliders:
            slider = self.position_sliders[axis]
            edit = self.position_edits[axis]

            real_value = value / self._slider_scale
            decimals = slider.property("decimals")
            edit.blockSignals(True)
            edit.setText(f"{real_value:.{decimals}f}")
            edit.blockSignals(False)

    def _on_position_slider_released(self, axis: str) -> None:
        """Handle position slider release - send move command."""
        if axis in self.position_sliders:
            slider = self.position_sliders[axis]
            real_value = slider.value() / self._slider_scale
            self._send_position_command(axis, real_value)

    def _chamber_bounds_display_voxels(self) -> Optional[np.ndarray]:
        """Chamber wireframe extent in display voxel coordinates, as a 2x3
        array [[z_min, y_min, x_min], [z_max, y_max, x_max]].

        Mirrors the math in `chamber_visualization_manager._setup_chamber` so
        the safety gate tests against exactly the wireframe the user sees.
        X and Z span the full display volume; Y is the chamber subset derived
        from `sample_chamber.chamber_below_anchor_mm + chamber_above_anchor_mm`.
        """
        if self.voxel_storage is None:
            return None
        dims = self.voxel_storage.display_dims  # (Z, Y, X)
        stage_ctrl = self._config.get("stage_control", {})
        y_range = stage_ctrl.get("y_range_mm", [0.0, float(dims[1]) * 0.05])
        vsize_mm = float(self.voxel_storage.config.display_voxel_size[0]) / 1000.0
        sc = self._config.get("sample_chamber", {})
        chamber_height_mm = sc.get("chamber_below_anchor_mm", 10.0) + sc.get(
            "chamber_above_anchor_mm", 5.0
        )
        y_top_vox = min(float(y_range[1]) / vsize_mm, float(dims[1]))
        y_bot_vox = max((float(y_range[1]) - chamber_height_mm) / vsize_mm, 0.0)
        return np.array(
            [
                [0.0, y_bot_vox, 0.0],
                [float(dims[0]), y_top_vox, float(dims[2])],
            ]
        )

    def _chamber_wall_protrusions_vox(
        self, corners_zyx_vox: np.ndarray, margin_vox: float
    ) -> np.ndarray:
        """Per-wall signed distance (in display voxels) by which the AABB
        corners protrude past each chamber wall, with `margin_vox` applied.

        Positive value on a face means at least one corner is beyond the
        "safe" side of that wall by that many voxels; negative values are
        safe. Order: [X low, X high, Y low, Y high, Z low, Z high] — naming
        refers to the napari voxel axis direction, which is the same frame
        the chamber wireframe is drawn in.
        """
        chamber = self._chamber_bounds_display_voxels()
        if chamber is None:
            return np.full(6, -np.inf)
        z_lo, y_lo, x_lo = chamber[0]
        z_hi, y_hi, x_hi = chamber[1]
        zs = corners_zyx_vox[:, 0]
        ys = corners_zyx_vox[:, 1]
        xs = corners_zyx_vox[:, 2]
        return np.array(
            [
                (x_lo + margin_vox) - xs.min(),
                xs.max() - (x_hi - margin_vox),
                (y_lo + margin_vox) - ys.min(),
                ys.max() - (y_hi - margin_vox),
                (z_lo + margin_vox) - zs.min(),
                zs.max() - (z_hi - margin_vox),
            ]
        )

    def _step_chamber_impact_check(self, target_pos) -> Tuple[bool, str]:
        """Holder-vs-CAD-chamber collision check using the STEP overlay.

        Gated by `step_chamber.collision.enabled` (default false). Returns
        (True, reason) if the holder shaft would intrude into a chamber
        surface at the target position by more than the configured margin.

        Conservative: fails open (returns clear) if anything is missing
        (overlay not loaded, config flag off, no holder dims).
        """
        try:
            step_cfg = self._config.get("step_chamber") or {}
            coll_cfg = step_cfg.get("collision") or {}
            if not coll_cfg.get("enabled", False):
                return False, ""
            overlay = (
                getattr(self, "_chamber_viz", None) and self._chamber_viz.step_overlay
            )
            if overlay is None:
                return False, ""
            # holder_diameter_mm is HARDWARE; never default. A wrong holder
            # size could miss real wall collisions. Require explicit config.
            holder_diameter_mm = self._config.get("sample_chamber", {}).get(
                "holder_diameter_mm"
            )
            if holder_diameter_mm is None:
                raise ValueError(
                    "sample_chamber.holder_diameter_mm is missing from the "
                    "visualization config. This is a HARDWARE value (no safe "
                    "default exists) — set it in visualization_3d_config.yaml "
                    "to the diameter of your installed sample holder in mm."
                )
            holder_diameter_mm = float(holder_diameter_mm)
            shaft_r = max(holder_diameter_mm / 2.0, 1e-3)
            margin_mm = float(coll_cfg.get("margin_mm", 0.25))
            d = overlay.distance_to_holder(
                target_pos.x,
                target_pos.y,
                target_pos.z,
                shaft_radius_mm=shaft_r,
            )
            if d < margin_mm:
                if d < 0:
                    reason = f"STEP chamber: holder intrudes by {-d:.2f} mm"
                else:
                    reason = (
                        f"STEP chamber: holder within {margin_mm - d:.2f} mm "
                        f"of safety margin (clearance {d:.2f} mm)"
                    )
                return True, reason
            return False, ""
        except Exception as e:
            self.logger.debug(f"STEP chamber impact check failed: {e}")
            return False, ""

    def _would_impact_chamber(self, target_pos) -> Tuple[bool, str]:
        """Predict whether dispatching `target_pos` would push the loaded data's
        bounding box into (or further into) a chamber wall.

        Works uniformly for every data source — live tile data, stitched
        data, session restores, test data — because all of them render
        through `voxel_storage.display_cache` and the same
        rotation+translation transform.

        Compares pre-move vs post-move AABBs per wall and only flags walls
        where the move would worsen the protrusion, so samples that already
        extend outside the chamber for legitimate reasons (e.g. large
        stitched volumes) don't trigger a popup on every unrelated slider
        nudge.

        Returns:
            (would_impact, reason) — reason names the offending wall(s) and
            the worsening distance in mm.
        """
        safety_cfg = self._config.get("safety", {})
        if not safety_cfg.get("enabled", True):
            return False, ""

        # Optional STEP-chamber collision check — only runs when both the STEP
        # overlay is loaded AND its collision check is enabled in config. This
        # is an additional, geometry-aware check on top of the rectangular
        # AABB check below; it tests the holder shaft (not the data AABB)
        # against the actual CAD chamber surfaces.
        step_hit, step_reason = self._step_chamber_impact_check(target_pos)
        if step_hit:
            return True, step_reason

        if not self.voxel_storage:
            return False, ""

        try:
            holder_voxels = np.array(
                [
                    self.holder_position["x"],
                    self.holder_position["y"],
                    self.holder_position["z"],
                ]
            )
        except (AttributeError, KeyError, TypeError):
            holder_voxels = None

        # Skip R-only moves if warn_on_rotation is disabled
        current = self.last_stage_position or {"x": 0, "y": 0, "z": 0, "r": 0}
        pure_rotation = (
            abs(target_pos.x - current.get("x", 0)) < 1e-4
            and abs(target_pos.y - current.get("y", 0)) < 1e-4
            and abs(target_pos.z - current.get("z", 0)) < 1e-4
            and abs(target_pos.r - current.get("r", 0)) > 1e-4
        )
        if pure_rotation and not safety_cfg.get("warn_on_rotation", True):
            return False, ""

        pre = self.voxel_storage.get_data_aabb_display_voxels(current, holder_voxels)
        if pre is None:
            # No data loaded (or reference position unset) — nothing to protect.
            return False, ""

        target_dict = {
            "x": target_pos.x,
            "y": target_pos.y,
            "z": target_pos.z,
            "r": target_pos.r,
        }
        post = self.voxel_storage.get_data_aabb_display_voxels(
            target_dict, holder_voxels
        )
        if post is None:
            return False, ""

        # Convert margin from mm to display voxels so the comparison stays in
        # a single coordinate system.
        voxel_size_um = float(self.voxel_storage.config.display_voxel_size[0])
        margin_mm = float(safety_cfg.get("margin_mm", 0.5))
        margin_vox = margin_mm * 1000.0 / voxel_size_um

        pre_d = self._chamber_wall_protrusions_vox(pre, margin_vox)
        post_d = self._chamber_wall_protrusions_vox(post, margin_vox)

        face_names = ["X low", "X high", "Y low", "Y high", "Z low", "Z high"]
        WORSEN_TOL_VOX = 1e-3
        worsened = []
        for i, name in enumerate(face_names):
            if post_d[i] > 0 and post_d[i] > pre_d[i] + WORSEN_TOL_VOX:
                mm_over = post_d[i] * voxel_size_um / 1000.0
                worsened.append(f"{name} wall by {mm_over:.2f} mm")

        if worsened:
            reason = "; ".join(worsened)
            self.logger.debug(
                f"Chamber impact predicted for target "
                f"(X={target_pos.x:.3f}, Y={target_pos.y:.3f}, "
                f"Z={target_pos.z:.3f}, R={target_pos.r:.1f}°): {reason}"
            )
            return True, reason
        return False, ""

    def _confirm_move_if_risky(self, target_pos) -> bool:
        """Run the chamber-impact safety check and, on risk, show a confirmation
        popup. Returns True if the caller should proceed with the move, False
        to abort. Any exception inside the check is swallowed (fail-open so the
        viewer never blocks moves because of a safety-code bug).
        """
        try:
            risky, reason = self._would_impact_chamber(target_pos)
        except Exception as e:
            self.logger.warning(
                f"Chamber impact check failed, allowing move: {e}", exc_info=True
            )
            return True
        if not risky:
            return True

        from PyQt5.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            self,
            "Sample Holder Impact Warning",
            (
                "Sample may physically impact edge of sample holder.\n\n"
                f"Predicted protrusion at: {reason}\n\n"
                "Proceed?"
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            self.logger.warning(f"Move aborted by user (chamber impact risk: {reason})")
            # Snap sliders/edits back to the last-known good position so the UI
            # reflects that the move did not happen.
            lp = self.last_stage_position or {}
            self._on_position_changed(
                lp.get("x", 0), lp.get("y", 0), lp.get("z", 0), lp.get("r", 0)
            )
            return False
        return True

    def _send_position_command(self, axis: str, value: float) -> None:
        """Send a movement command to the specified axis.

        Args:
            axis: The axis to move ('x', 'y', 'z', or 'r')
            value: The target position value
        """
        if not self.movement_controller:
            return

        try:
            from py2flamingo.models.microscope import Position

            current = self.last_stage_position or {"x": 0, "y": 0, "z": 0, "r": 0}

            # No-op guard: skip moves to the position we are already at. The
            # value QLineEdit fields fire editingFinished on every focus change
            # (not just real edits, and Qt can re-emit it), which otherwise
            # issues a stream of "move to current position" commands. Those
            # collide with any genuine in-flight move and surface as scary
            # "Movement already in progress" errors. (axis is mm except r=deg.)
            current_value = current.get(axis, 0.0)
            tolerance = 1e-2 if axis == "r" else 1e-3
            if abs(value - current_value) < tolerance:
                self.logger.debug(
                    f"Skipping no-op {axis.upper()} move (target {value:.3f} "
                    f"== current {current_value:.3f})"
                )
                return

            target = Position(
                x=current.get("x", 0),
                y=current.get("y", 0),
                z=current.get("z", 0),
                r=current.get("r", 0),
            )
            setattr(target, axis, value)
            if not self._confirm_move_if_risky(target):
                return

            self.movement_controller.move_absolute(axis, value, verify=False)
            self.logger.info(f"Moving {axis.upper()} to {value:.3f}")
        except Exception as e:
            # A rejected concurrent move ("Movement already in progress") is an
            # expected race, not a fault — log it quietly so it doesn't trigger
            # an ERROR-level push notification. Real failures stay at ERROR.
            if "already in progress" in str(e).lower():
                self.logger.warning(f"Move {axis.upper()} skipped: {e}")
            else:
                self.logger.error(f"Error moving {axis}: {e}")

    def _on_colormap_changed(self, colormap: str) -> None:
        """Handle colormap selection change."""
        self._colormap = colormap
        self._update_live_display()

    def _on_auto_scale_changed(self, state: int) -> None:
        """Handle auto-scale checkbox change."""
        self._auto_scale = state == Qt.Checked
        enabled = not self._auto_scale
        self.min_intensity_spinbox.setEnabled(enabled)
        self.max_intensity_spinbox.setEnabled(enabled)
        self.range_slider.setEnabled(enabled)
        self._update_live_display()

    def _on_min_spinbox_changed(self, value: int) -> None:
        """Handle min intensity spinbox change - update slider and display."""
        self._intensity_min = value
        # Ensure min doesn't exceed max
        if value > self._intensity_max:
            self.max_intensity_spinbox.setValue(value)
        # Sync range slider with spinboxes
        self.range_slider.blockSignals(True)
        self.range_slider.setValue((self._intensity_min, self._intensity_max))
        self.range_slider.blockSignals(False)
        self._update_live_display()

    def _on_max_spinbox_changed(self, value: int) -> None:
        """Handle max intensity spinbox change - update slider and display."""
        self._intensity_max = value
        # Ensure max doesn't go below min
        if value < self._intensity_min:
            self.min_intensity_spinbox.setValue(value)
        # Sync range slider with spinboxes
        self.range_slider.blockSignals(True)
        self.range_slider.setValue((self._intensity_min, self._intensity_max))
        self.range_slider.blockSignals(False)
        self._update_live_display()

    def _on_range_slider_changed(self, value: tuple) -> None:
        """Handle range slider change - update spinboxes and display."""
        min_val, max_val = value
        self._intensity_min = min_val
        self._intensity_max = max_val
        # Sync spinboxes with slider
        self.min_intensity_spinbox.blockSignals(True)
        self.max_intensity_spinbox.blockSignals(True)
        self.min_intensity_spinbox.setValue(min_val)
        self.max_intensity_spinbox.setValue(max_val)
        self.min_intensity_spinbox.blockSignals(False)
        self.max_intensity_spinbox.blockSignals(False)
        self._update_live_display()

    # ----- Image transformation setters (driven by Image Controls window) -----

    @pyqtSlot(int)
    def set_rotation(self, angle: int) -> None:
        """Set live-display rotation (0, 90, 180, 270) and redisplay."""
        if angle in (0, 90, 180, 270):
            self._rotation = angle
            self._update_live_display()

    @pyqtSlot(bool)
    def set_flip_horizontal(self, enabled: bool) -> None:
        """Set horizontal flip for the live display and redisplay."""
        self._flip_horizontal = bool(enabled)
        self._update_live_display()

    @pyqtSlot(bool)
    def set_flip_vertical(self, enabled: bool) -> None:
        """Set vertical flip for the live display and redisplay."""
        self._flip_vertical = bool(enabled)
        self._update_live_display()

    @pyqtSlot(str)
    def set_colormap(self, colormap: str) -> None:
        """Set the live-display colormap and redisplay.

        Keeps the inline colormap combo in sync (without re-emitting).
        """
        self._colormap = colormap
        if hasattr(self, "colormap_combo"):
            self.colormap_combo.blockSignals(True)
            self.colormap_combo.setCurrentText(colormap)
            self.colormap_combo.blockSignals(False)
        self._update_live_display()

    @pyqtSlot(bool)
    def set_crosshair(self, enabled: bool) -> None:
        """Toggle the center crosshair overlay on the live display."""
        self._show_crosshair = bool(enabled)
        self._update_live_display()

    @pyqtSlot(bool)
    def set_auto_scale(self, enabled: bool) -> None:
        """Set auto-scale state and redisplay.

        Keeps the inline auto-scale checkbox and manual range controls in sync.
        """
        self._auto_scale = bool(enabled)
        if hasattr(self, "auto_scale_checkbox"):
            self.auto_scale_checkbox.blockSignals(True)
            self.auto_scale_checkbox.setChecked(self._auto_scale)
            self.auto_scale_checkbox.blockSignals(False)
        manual = not self._auto_scale
        for name in ("min_intensity_spinbox", "max_intensity_spinbox", "range_slider"):
            if hasattr(self, name):
                getattr(self, name).setEnabled(manual)
        self._update_live_display()

    @pyqtSlot(int, int)
    def _sync_contrast_widgets(self, min_val: int, max_val: int) -> None:
        """Update the min/max spinboxes + range slider to (min, max).

        Signals are blocked so this never re-triggers the manual handlers /
        redisplay — safe to call from inside ``_update_live_display`` (e.g. to
        show the live auto-contrast values). Values are clamped to the widgets'
        integer range.
        """
        min_val = int(round(min_val))
        max_val = int(round(max_val))
        if hasattr(self, "min_intensity_spinbox"):
            self.min_intensity_spinbox.blockSignals(True)
            self.min_intensity_spinbox.setValue(min_val)
            self.min_intensity_spinbox.blockSignals(False)
        if hasattr(self, "max_intensity_spinbox"):
            self.max_intensity_spinbox.blockSignals(True)
            self.max_intensity_spinbox.setValue(max_val)
            self.max_intensity_spinbox.blockSignals(False)
        if hasattr(self, "range_slider"):
            self.range_slider.blockSignals(True)
            self.range_slider.setValue((min_val, max_val))
            self.range_slider.blockSignals(False)

    def set_intensity_range(self, min_val: int, max_val: int) -> None:
        """Set the manual intensity range and redisplay.

        Keeps the inline spinboxes/range slider in sync (without re-emitting).
        """
        self._intensity_min = min_val
        self._intensity_max = max_val
        self._sync_contrast_widgets(min_val, max_val)
        self._update_live_display()

    def _on_led_group_toggled(self, checked: bool) -> None:
        """Handle LED group checkbox toggle.

        When unchecked, hide all LED-group layers (channel 8+).
        When checked, restore their visibility based on individual checkboxes.
        """
        for ch_id in range(8, self._num_channels):
            layer = self.channel_layers.get(ch_id) if self.channel_layers else None
            if layer is not None:
                try:
                    if checked:
                        cb = self.channel_checkboxes.get(ch_id)
                        layer.visible = cb.isChecked() if cb else False
                    else:
                        layer.visible = False
                except Exception as e:
                    self.logger.warning(
                        f"Could not set visibility for LED channel {ch_id}: {e}"
                    )
        self._update_plane_views()

    def _on_right_side_toggled(self, checked: bool) -> None:
        """Handle Right Side group checkbox toggle.

        When unchecked, hide all right-side channels (4-7).
        When checked, restore their visibility based on individual checkboxes.
        Channel 8 (LED) is governed by its own group and is not affected here.
        """
        for ch_id in range(4, min(8, self._num_channels)):
            layer = self.channel_layers.get(ch_id) if self.channel_layers else None
            if layer is not None:
                try:
                    if checked:
                        cb = self.channel_checkboxes.get(ch_id)
                        layer.visible = cb.isChecked() if cb else False
                    else:
                        layer.visible = False
                except Exception as e:
                    self.logger.warning(
                        f"Could not set visibility for channel {ch_id}: {e}"
                    )
        self._update_plane_views()

    def _on_channel_visibility_changed(self, channel: int, state: int) -> None:
        """Handle channel visibility checkbox change."""
        visible = state == Qt.Checked
        self._channel_states[channel]["visible"] = visible
        self.logger.debug(f"Channel {channel} visibility: {visible}")

        # In grayscale mode, only one channel can be visible at a time
        if self._grayscale_mode and visible:
            for ch_id, cb in self.channel_checkboxes.items():
                if ch_id != channel and cb.isChecked():
                    cb.blockSignals(True)
                    cb.setChecked(False)
                    cb.blockSignals(False)
                    self._channel_states[ch_id]["visible"] = False
                    layer = (
                        self.channel_layers.get(ch_id) if self.channel_layers else None
                    )
                    if layer is not None:
                        try:
                            layer.visible = False
                        except Exception:
                            pass
            # Set this channel to grayscale colormap
            if self.channel_layers:
                layer = self.channel_layers.get(channel)
                if layer is not None:
                    try:
                        layer.colormap = "gray"
                    except Exception:
                        pass

        # Toggle visibility on the actual napari layer
        if self.channel_layers:
            layer = self.channel_layers.get(channel)
            if layer is not None:
                try:
                    layer.visible = visible
                except Exception as e:
                    self.logger.warning(
                        f"Could not set visibility for channel {channel}: {e}"
                    )

        # Mirror to paired channel when sides are linked
        if self._link_sides and channel < 4:
            self._mirror_to_right(channel, visibility=visible)

        # Update 2D plane views with new visibility settings
        self._update_plane_views()

    def _on_grayscale_toggled(self, checked: bool) -> None:
        """Toggle grayscale mode — show one channel at a time in gray."""
        self._grayscale_mode = checked

        if checked:
            # Entering grayscale: save current colormaps and visibility
            self._saved_colormaps.clear()
            self._saved_visibility.clear()

            for ch_id, cb in self.channel_checkboxes.items():
                self._saved_visibility[ch_id] = cb.isChecked()
                layer = self.channel_layers.get(ch_id) if self.channel_layers else None
                if layer is not None:
                    colormap_name = (
                        layer.colormap.name
                        if hasattr(layer.colormap, "name")
                        else str(layer.colormap)
                    )
                    self._saved_colormaps[ch_id] = colormap_name

            # Pick first visible channel (or first with data)
            active_ch = None
            for ch_id, cb in self.channel_checkboxes.items():
                if cb.isChecked() and cb.isEnabled():
                    active_ch = ch_id
                    break
            if active_ch is None:
                for ch_id, cb in self.channel_checkboxes.items():
                    if cb.isEnabled():
                        active_ch = ch_id
                        break

            # Uncheck all others, set active to gray
            for ch_id, cb in self.channel_checkboxes.items():
                if ch_id == active_ch:
                    cb.blockSignals(True)
                    cb.setChecked(True)
                    cb.blockSignals(False)
                    self._channel_states[ch_id]["visible"] = True
                    layer = (
                        self.channel_layers.get(ch_id) if self.channel_layers else None
                    )
                    if layer is not None:
                        layer.visible = True
                        layer.colormap = "gray"
                else:
                    cb.blockSignals(True)
                    cb.setChecked(False)
                    cb.blockSignals(False)
                    self._channel_states[ch_id]["visible"] = False
                    layer = (
                        self.channel_layers.get(ch_id) if self.channel_layers else None
                    )
                    if layer is not None:
                        layer.visible = False
        else:
            # Leaving grayscale: restore colormaps and visibility
            for ch_id, cb in self.channel_checkboxes.items():
                # Restore colormap
                if ch_id in self._saved_colormaps and self.channel_layers:
                    layer = self.channel_layers.get(ch_id)
                    if layer is not None:
                        try:
                            layer.colormap = self._saved_colormaps[ch_id]
                        except Exception:
                            pass

                # Restore visibility
                was_visible = self._saved_visibility.get(ch_id, False)
                cb.blockSignals(True)
                cb.setChecked(was_visible)
                cb.blockSignals(False)
                self._channel_states[ch_id]["visible"] = was_visible
                if self.channel_layers:
                    layer = self.channel_layers.get(ch_id)
                    if layer is not None:
                        layer.visible = was_visible

            self._saved_colormaps.clear()
            self._saved_visibility.clear()

        self._update_plane_views()

    def _on_link_sides_toggled(self, checked: bool) -> None:
        """Toggle linked Left/Right side channel controls."""
        self._link_sides = checked

        if checked:
            # Rename Left Side → Both Sides, disable Right Side
            self._left_side_group.setTitle("Both Sides")
            if hasattr(self, "_right_side_group"):
                self._right_side_group.setEnabled(False)
                # Sync right channels to match left channels now
                self._sync_right_to_left()
        else:
            # Restore labels and enable Right Side
            self._left_side_group.setTitle("Left Side")
            if hasattr(self, "_right_side_group"):
                self._right_side_group.setEnabled(True)

    def _sync_right_to_left(self) -> None:
        """Copy left channel (0-3) visibility and contrast to right channels (4-7)."""
        for left_ch in range(min(4, self._num_channels)):
            right_ch = left_ch + 4
            if right_ch >= self._num_channels:
                break

            # Sync visibility
            left_cb = self.channel_checkboxes.get(left_ch)
            right_cb = self.channel_checkboxes.get(right_ch)
            if left_cb and right_cb:
                right_cb.blockSignals(True)
                right_cb.setChecked(left_cb.isChecked())
                right_cb.blockSignals(False)
                self._channel_states[right_ch]["visible"] = left_cb.isChecked()
                if self.channel_layers:
                    layer = self.channel_layers.get(right_ch)
                    if layer is not None:
                        layer.visible = left_cb.isChecked()

            # Sync contrast
            left_slider = self.channel_contrast_sliders.get(left_ch)
            right_slider = self.channel_contrast_sliders.get(right_ch)
            if left_slider and right_slider:
                val = left_slider.value()
                right_slider.blockSignals(True)
                right_slider.setValue(val)
                right_slider.blockSignals(False)
                self._channel_states[right_ch]["contrast_min"] = val[0]
                self._channel_states[right_ch]["contrast_max"] = val[1]
                if self.channel_layers:
                    layer = self.channel_layers.get(right_ch)
                    if layer is not None:
                        self._apply_contrast(layer, right_ch, val[0], val[1])

            # Sync spinboxes
            left_min = self.channel_min_spins.get(left_ch)
            right_min = self.channel_min_spins.get(right_ch)
            if left_min and right_min:
                right_min.blockSignals(True)
                right_min.setValue(left_min.value())
                right_min.blockSignals(False)
            left_max = self.channel_max_spins.get(left_ch)
            right_max = self.channel_max_spins.get(right_ch)
            if left_max and right_max:
                right_max.blockSignals(True)
                right_max.setValue(left_max.value())
                right_max.blockSignals(False)

        self._update_plane_views()

    def _mirror_to_right(
        self,
        left_ch: int,
        visibility: bool = None,
        contrast: tuple = None,
    ) -> None:
        """Mirror a single left channel change to its right-side pair."""
        right_ch = left_ch + 4
        if right_ch >= self._num_channels:
            return

        if visibility is not None:
            right_cb = self.channel_checkboxes.get(right_ch)
            if right_cb:
                right_cb.blockSignals(True)
                right_cb.setChecked(visibility)
                right_cb.blockSignals(False)
                self._channel_states[right_ch]["visible"] = visibility
                if self.channel_layers:
                    layer = self.channel_layers.get(right_ch)
                    if layer is not None:
                        layer.visible = visibility

        if contrast is not None:
            min_val, max_val = contrast
            self._channel_states[right_ch]["contrast_min"] = min_val
            self._channel_states[right_ch]["contrast_max"] = max_val
            right_slider = self.channel_contrast_sliders.get(right_ch)
            if right_slider:
                right_slider.blockSignals(True)
                right_slider.setValue((min_val, max_val))
                right_slider.blockSignals(False)
            right_min = self.channel_min_spins.get(right_ch)
            if right_min:
                right_min.blockSignals(True)
                right_min.setValue(min_val)
                right_min.blockSignals(False)
            right_max = self.channel_max_spins.get(right_ch)
            if right_max:
                right_max.blockSignals(True)
                right_max.setValue(max_val)
                right_max.blockSignals(False)
            if self.channel_layers:
                layer = self.channel_layers.get(right_ch)
                if layer is not None:
                    self._apply_contrast(layer, right_ch, min_val, max_val)

    def _on_channel_contrast_changed(self, channel: int, value: tuple) -> None:
        """Handle channel contrast range slider change.

        Args:
            channel: Channel index (0-3)
            value: Tuple of (min, max) contrast values from QRangeSlider
        """
        min_val, max_val = value
        self._channel_states[channel]["contrast_min"] = min_val
        self._channel_states[channel]["contrast_max"] = max_val

        # Update min/max spinboxes
        if channel in self.channel_min_spins:
            self.channel_min_spins[channel].blockSignals(True)
            self.channel_min_spins[channel].setValue(min_val)
            self.channel_min_spins[channel].blockSignals(False)
        if channel in self.channel_max_spins:
            self.channel_max_spins[channel].blockSignals(True)
            self.channel_max_spins[channel].setValue(max_val)
            self.channel_max_spins[channel].blockSignals(False)

        # Update contrast on the actual napari layer
        if self.channel_layers:
            layer = self.channel_layers.get(channel)
            if layer is not None:
                self._apply_contrast(layer, channel, min_val, max_val)

        self.logger.debug(f"Channel {channel} contrast range: [{min_val}, {max_val}]")

        # Mirror to paired channel when sides are linked
        if self._link_sides and channel < 4:
            self._mirror_to_right(channel, contrast=(min_val, max_val))

        # Update 2D plane views with new contrast settings
        self._update_plane_views()

    def _on_channel_contrast_spin_changed(self, channel: int, is_min: bool) -> None:
        """Handle channel contrast spinbox edit.

        Args:
            channel: Channel index (0-3)
            is_min: True if the min spinbox changed, False if max
        """
        min_spin = self.channel_min_spins.get(channel)
        max_spin = self.channel_max_spins.get(channel)
        if min_spin is None or max_spin is None:
            return

        min_val = min_spin.value()
        max_val = max_spin.value()

        # Ensure min < max
        if min_val >= max_val:
            if is_min:
                min_val = max(max_val - 1, 0)
                min_spin.blockSignals(True)
                min_spin.setValue(min_val)
                min_spin.blockSignals(False)
            else:
                max_val = min(min_val + 1, 65535)
                max_spin.blockSignals(True)
                max_spin.setValue(max_val)
                max_spin.blockSignals(False)

        # Update slider
        slider = self.channel_contrast_sliders.get(channel)
        if slider:
            current_max = slider.maximum()
            if max_val > current_max:
                slider.setRange(0, max(max_val + 100, 1000))
            slider.blockSignals(True)
            slider.setValue((min_val, max_val))
            slider.blockSignals(False)

        # Update channel state
        self._channel_states[channel]["contrast_min"] = min_val
        self._channel_states[channel]["contrast_max"] = max_val

        # Update napari layer
        if self.channel_layers:
            layer = self.channel_layers.get(channel)
            if layer is not None:
                self._apply_contrast(layer, channel, min_val, max_val)

        # Mirror to paired channel when sides are linked
        if self._link_sides and channel < 4:
            self._mirror_to_right(channel, contrast=(min_val, max_val))

        self._update_plane_views()

    def _display_scale(self, ch_id: int) -> float:
        """Raw counts per displayed unit for a channel (1.0 unless 8-bit)."""
        if not self.voxel_storage:
            return 1.0
        return float(
            getattr(self.voxel_storage, "channel_display_scale", {}).get(ch_id, 1.0)
        )

    def _apply_contrast(self, layer, ch_id: int, min_raw, max_raw) -> None:
        """Set a layer's contrast from limits expressed in RAW counts.

        The sliders and spinboxes always speak raw camera counts, so the
        numbers a user tunes mean the same thing whether or not Memory
        Efficient is on. Only the value handed to napari is divided by the
        channel's display scale.
        """
        scale = self._display_scale(ch_id)
        if scale != 1.0:
            min_raw = min_raw / scale
            max_raw = max_raw / scale
            if max_raw <= min_raw:
                max_raw = min_raw + 1
        layer.contrast_limits = [min_raw, max_raw]

    def _auto_contrast_channels(self) -> None:
        """Calculate and apply contrast based on actual data statistics."""
        if not self.channel_layers:
            return

        for ch_id, layer in self.channel_layers.items():
            volume = np.asarray(layer.data)
            if volume is None or volume.size == 0:
                continue

            # Subsample large volumes to avoid locking up on stitched data
            # (~6 GB per channel). Sample ~1M voxels max.
            max_sample = 1_000_000
            if volume.size > max_sample:
                step = max(1, int((volume.size / max_sample) ** (1.0 / volume.ndim)))
                sample = volume[
                    tuple(slice(None, None, step) for _ in range(volume.ndim))
                ]
            else:
                sample = volume

            # Calculate percentile-based contrast (5th to 99.9th percentile)
            non_zero = sample[sample > 0]
            if len(non_zero) == 0:
                continue

            # Percentiles come from layer data, which is in DISPLAY units;
            # convert back to raw counts so the sliders below (and everything
            # else in this class) keep speaking one unit.
            scale = self._display_scale(ch_id)
            min_val = int(np.percentile(non_zero, 5) * scale)
            max_val = int(np.percentile(non_zero, 99.9) * scale)

            # Ensure min < max
            if max_val <= min_val:
                max_val = min_val + max(10, int(scale))

            # Update layer contrast
            self._apply_contrast(layer, ch_id, min_val, max_val)

            # Update UI slider and labels
            if ch_id in self.channel_contrast_sliders:
                slider = self.channel_contrast_sliders[ch_id]
                # Expand slider range if needed
                current_max = slider.maximum()
                if max_val > current_max:
                    slider.setRange(0, max(max_val + 100, 1000))
                slider.blockSignals(True)
                slider.setValue((min_val, max_val))
                slider.blockSignals(False)

            if ch_id in self.channel_min_spins:
                self.channel_min_spins[ch_id].blockSignals(True)
                self.channel_min_spins[ch_id].setValue(min_val)
                self.channel_min_spins[ch_id].blockSignals(False)
            if ch_id in self.channel_max_spins:
                self.channel_max_spins[ch_id].blockSignals(True)
                self.channel_max_spins[ch_id].setValue(max_val)
                self.channel_max_spins[ch_id].blockSignals(False)

            # Update channel state
            self._channel_states[ch_id]["contrast_min"] = min_val
            self._channel_states[ch_id]["contrast_max"] = max_val

            self.logger.info(f"Auto-contrast channel {ch_id}: [{min_val}, {max_val}]")

    def _enable_channel_controls(self, ch_id: int, enabled: bool) -> None:
        """Enable or disable the UI controls for a single channel."""
        checkbox = self.channel_checkboxes.get(ch_id)
        slider = self.channel_contrast_sliders.get(ch_id)
        min_spin = self.channel_min_spins.get(ch_id)
        max_spin = self.channel_max_spins.get(ch_id)

        if checkbox:
            checkbox.setEnabled(enabled)
            if enabled:
                checkbox.setChecked(True)
                self._channel_states[ch_id]["visible"] = True
            else:
                checkbox.setChecked(False)
                self._channel_states[ch_id]["visible"] = False
        if slider:
            slider.setEnabled(enabled)
        if min_spin:
            min_spin.setEnabled(enabled)
        if max_spin:
            max_spin.setEnabled(enabled)

    def _update_channel_availability(self) -> None:
        """Enable/disable channel controls based on whether data exists."""
        if not self.voxel_storage:
            return

        # Ensure vispy visuals exist before setting visibility
        if hasattr(self, "_chamber_viz"):
            self._chamber_viz.ensure_layers_registered()

        channels_config = self._config.get("channels", [])

        for ch_id in range(self._num_channels):
            has_data = self.voxel_storage.has_data(ch_id)
            checkbox = self.channel_checkboxes.get(ch_id)
            slider = self.channel_contrast_sliders.get(ch_id)
            min_spin = self.channel_min_spins.get(ch_id)
            max_spin = self.channel_max_spins.get(ch_id)

            if checkbox and has_data and not checkbox.isEnabled():
                # Auto-enable on first data arrival
                checkbox.setEnabled(True)
                checkbox.setChecked(True)
                if slider:
                    slider.setEnabled(True)
                if min_spin:
                    min_spin.setEnabled(True)
                if max_spin:
                    max_spin.setEnabled(True)

                # Explicitly set layer visibility (don't rely only on signal)
                if ch_id in self.channel_layers:
                    try:
                        self.channel_layers[ch_id].visible = True
                    except Exception as e:
                        self.logger.warning(f"Could not set layer {ch_id} visible: {e}")
                    self._channel_states[ch_id]["visible"] = True

                name = (
                    channels_config[ch_id].get("name", f"Ch {ch_id}")
                    if ch_id < len(channels_config)
                    else f"Ch {ch_id}"
                )
                checkbox.setToolTip(
                    f"{name} — Data available. Click to toggle visibility."
                )
                self.logger.info(f"Channel {ch_id} auto-enabled (data received)")

                # Auto-expand right side group when right-side data arrives
                if 4 <= ch_id < 8 and hasattr(self, "_right_side_group"):
                    if not self._right_side_group.isChecked():
                        self._right_side_group.setChecked(True)
                # Auto-expand LED group when LED data arrives
                elif ch_id >= 8 and hasattr(self, "_led_group"):
                    if not self._led_group.isChecked():
                        self._led_group.setChecked(True)

    def _get_viewer(self):
        """Get the napari viewer owned by this Sample View."""
        return self.viewer

    # ========== Dialog Launchers ==========

    def _on_saved_positions_clicked(self) -> None:
        """Open saved positions dialog."""
        from py2flamingo.views.position_history_dialog import PositionHistoryDialog

        if not self.movement_controller:
            self.logger.warning("No movement controller - cannot open position history")
            return

        try:
            dialog = PositionHistoryDialog(self.movement_controller, parent=self)
            dialog.exec_()
        except Exception as e:
            self.logger.error(f"Error opening position history: {e}")

    def _on_viewer_controls_clicked(self) -> None:
        """Open viewer controls dialog for napari layer settings."""
        dialog = ViewerControlsDialog(
            viewer_container=self,  # SampleView now owns viewer and channel_layers
            config=self._config,
            parent=self,
        )
        # Connect signal to update plane views when channel settings change
        dialog.plane_views_update_requested.connect(self._update_plane_views)
        dialog.exec_()

    def _on_export_data_clicked(self) -> None:
        """Export accumulated 3D data to file."""
        if not self.voxel_storage:
            self.logger.warning("No voxel storage - cannot export data")
            from PyQt5.QtWidgets import QMessageBox

            QMessageBox.warning(self, "Not Ready", "Voxel storage not initialized.")
            return

        from pathlib import Path

        from PyQt5.QtWidgets import QFileDialog, QMessageBox

        # Get last-used path from configuration service
        default_path = ""
        if self._configuration_service:
            saved_path = self._configuration_service.get_sample_3d_data_path()
            if saved_path and Path(saved_path).exists():
                default_path = saved_path

        # Basic export dialog
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export 3D Data",
            default_path,
            "TIFF Stack (*.tif);;NumPy Array (*.npy);;All Files (*)",
        )
        if file_path:
            # Remember the directory for next time
            if self._configuration_service:
                self._configuration_service.set_sample_3d_data_path(
                    str(Path(file_path).parent)
                )

            try:
                if self.voxel_storage:
                    data = self.voxel_storage.get_display_data()
                    if data is not None and data.size > 0:
                        if file_path.endswith(".npy"):
                            np.save(file_path, data)
                        else:
                            import tifffile

                            tifffile.imwrite(file_path, data)
                        self.logger.info(f"Exported data to {file_path}")
                        QMessageBox.information(
                            self, "Export Complete", f"Data exported to:\n{file_path}"
                        )
                    else:
                        QMessageBox.warning(
                            self,
                            "No Data",
                            "No data to export. Use 'Populate from Live' first.",
                        )
            except Exception as e:
                self.logger.error(f"Export failed: {e}")
                QMessageBox.critical(self, "Export Error", f"Failed to export: {e}")

    def _on_load_test_data_clicked(self) -> None:
        """Load test data from file for benchmarking and testing."""
        from pathlib import Path

        from PyQt5.QtWidgets import QFileDialog, QMessageBox

        if not self.voxel_storage:
            QMessageBox.warning(
                self,
                "Not Ready",
                "Voxel storage not initialized. Open 3D visualization first.",
            )
            return

        # Get last-used path from configuration service
        default_path = ""
        if self._configuration_service:
            saved_path = self._configuration_service.get_sample_3d_data_path()
            if saved_path and Path(saved_path).exists():
                default_path = saved_path

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Load TIFF / Zarr / NumPy",
            default_path,
            "All Supported (*.zarr *.tif *.tiff *.npy);;Zarr Sessions (*.zarr);;TIFF Files (*.tif *.tiff);;NumPy Arrays (*.npy)",
        )

        if file_path:
            # Remember the directory for next time
            if self._configuration_service:
                self._configuration_service.set_sample_3d_data_path(
                    str(Path(file_path).parent)
                )

            try:
                from py2flamingo.visualization.session_manager import load_test_data

                success = load_test_data(Path(file_path), self.voxel_storage)

                if success:
                    self.logger.info(f"Loaded test data from {file_path}")
                    QMessageBox.information(
                        self,
                        "Data Loaded",
                        f"Test data loaded successfully from:\n{file_path}",
                    )
                    # Update visualization
                    self._update_visualization()
                else:
                    QMessageBox.warning(
                        self, "Load Failed", f"Failed to load data from:\n{file_path}"
                    )
            except Exception as e:
                self.logger.exception(f"Load test data failed: {e}")
                QMessageBox.critical(self, "Load Error", f"Error loading data: {e}")

    def _on_save_session_clicked(self) -> None:
        """Save current 3D data to an OME-Zarr session."""
        from PyQt5.QtWidgets import QInputDialog, QMessageBox

        if not self.voxel_storage:
            QMessageBox.warning(
                self,
                "Not Ready",
                "Voxel storage not initialized. Capture some data first.",
            )
            return

        try:
            from py2flamingo.visualization.session_manager import SessionManager

            if not SessionManager.is_available():
                QMessageBox.warning(
                    self,
                    "Zarr Not Available",
                    "zarr library not installed.\nInstall with: pip install zarr",
                )
                return

            # Prompt for session name
            session_name, ok = QInputDialog.getText(
                self,
                "Save Session",
                "Enter session name:",
                text=f"session_{time.strftime('%Y%m%d_%H%M')}",
            )

            if ok and session_name:
                manager = SessionManager()
                session_path = manager.save_session(
                    self.voxel_storage,
                    session_name,
                    description="Saved from Sample View",
                )

                self.logger.info(f"Session saved to {session_path}")
                QMessageBox.information(
                    self, "Session Saved", f"Session saved to:\n{session_path}"
                )
        except Exception as e:
            self.logger.exception(f"Save session failed: {e}")
            QMessageBox.critical(self, "Save Error", f"Error saving session: {e}")

    def _on_load_session_clicked(self) -> None:
        """Load a saved OME-Zarr session."""
        from PyQt5.QtWidgets import QFileDialog, QMessageBox

        if not self.voxel_storage:
            QMessageBox.warning(self, "Not Ready", "Voxel storage not initialized.")
            return

        try:
            from py2flamingo.visualization.session_manager import SessionManager

            if not SessionManager.is_available():
                QMessageBox.warning(
                    self,
                    "Zarr Not Available",
                    "zarr library not installed.\nInstall with: pip install zarr",
                )
                return

            # Get last-used path from configuration service (independent of other dialogs)
            start_path = str(SessionManager().session_dir)
            if self._configuration_service:
                saved_path = self._configuration_service.get_zarr_session_path()
                if saved_path:
                    start_path = saved_path

            # Open file dialog for .zarr directory
            file_path = QFileDialog.getExistingDirectory(
                self, "Select Session (.zarr folder)", start_path
            )

            if file_path and file_path.endswith(".zarr"):
                from pathlib import Path

                # Save the parent directory for next time
                if self._configuration_service:
                    self._configuration_service.set_zarr_session_path(
                        str(Path(file_path).parent)
                    )

                manager = SessionManager()
                metadata = manager.restore_to_storage(
                    self.voxel_storage, Path(file_path)
                )

                self.logger.info(f"Session loaded: {metadata.session_name}")
                QMessageBox.information(
                    self,
                    "Session Loaded",
                    f"Loaded session: {metadata.session_name}\n"
                    f"Total voxels: {metadata.total_voxels:,}",
                )

                # Sync last_stage_position from hardware so the transform
                # places loaded data at the correct chamber location
                self._load_current_positions()

                # Update visualization
                self._update_visualization()
                self._update_data_stats()

                # Enable channel controls now that data exists
                self._update_channel_availability()
                self._auto_contrast_channels()

                # Auto-enable focal move mode now that data is present
                if (
                    hasattr(self, "_move_data_to_focus_cb")
                    and not self._move_data_to_focus_cb.isChecked()
                ):
                    self._move_data_to_focus_cb.setChecked(True)
            elif file_path:
                QMessageBox.warning(
                    self, "Invalid Selection", "Please select a .zarr folder"
                )
        except Exception as e:
            self.logger.exception(f"Load session failed: {e}")
            QMessageBox.critical(self, "Load Error", f"Error loading session: {e}")

    def _on_load_stitched_clicked(self) -> None:
        """Browse for a stitching output directory and load it."""
        from PyQt5.QtWidgets import QFileDialog, QMessageBox

        if not self.voxel_storage:
            QMessageBox.warning(self, "Not Ready", "Voxel storage not initialized.")
            return

        start_path = str(Path.home())
        if self._configuration_service:
            saved = self._configuration_service.get_stitched_data_path()
            if saved and Path(saved).exists():
                start_path = saved

        dir_path = QFileDialog.getExistingDirectory(
            self, "Select Stitching Output Directory", start_path
        )
        if dir_path:
            if self._configuration_service:
                self._configuration_service.set_stitched_data_path(dir_path)
            self._load_stitched_from_path(dir_path)

    def _load_stitched_from_path(self, dir_path: str) -> None:
        """Load stitched OME-Zarr data as direct napari layers.

        Adds stitched volumes at their native resolution with correct
        scale/translate so they appear at the right world position in the
        viewer — independent of the display-cache chamber bounds.

        Shared by the Load Stitched button and stitching dialog completion.
        Searches for stitching_configuration.json in the given directory, its parent,
        and immediate subdirectories so the user can select the stitched output
        folder, a parent folder, or an individual .ome.zarr channel folder.
        """
        from PyQt5.QtWidgets import QApplication, QMessageBox, QProgressDialog

        if not self.viewer:
            QMessageBox.warning(self, "Not Ready", "3D viewer not initialized.")
            return

        # Find stitching_configuration.json — check selected dir, parent, and children
        selected = Path(dir_path)
        output_dir = None
        for candidate in [
            selected,
            selected.parent,
            *[d for d in selected.iterdir() if d.is_dir()],
        ]:
            if find_stitch_metadata(candidate) is not None:
                output_dir = candidate
                break

        if output_dir is None:
            self.logger.error(
                f"stitching_configuration.json not found in or near: {dir_path}"
            )
            QMessageBox.warning(
                self,
                "Metadata Not Found",
                f"stitching_configuration.json not found in:\n{dir_path}\n\n"
                "Select the stitching output folder that contains\n"
                "stitching_configuration.json and the .ome.zarr channel folders.",
            )
            return

        # Show progress dialog — volume loading can take 10+ seconds
        progress = QProgressDialog(
            "Reading stitched volume into memory...", None, 0, 0, self
        )
        progress.setWindowTitle("Loading Stitched Data")
        progress.setMinimumDuration(0)
        progress.setWindowModality(Qt.WindowModal)

        # Estimate file size for the status message
        import json

        meta_path = find_stitch_metadata(output_dir)
        metadata = json.loads(meta_path.read_text())
        # Provenance for the connect-time reload prompt: prefer a microscope name
        # recorded in the metadata, else attribute to the active scope at load.
        self.note_data_microscope(
            metadata.get("microscope") or metadata.get("microscope_name")
        )
        store_name = metadata.get("store_path", "")
        store_file = output_dir / store_name
        if store_file.exists() and store_file.is_file():
            size_gb = store_file.stat().st_size / (1024**3)
            progress.setLabelText(
                f"Reading {store_name} ({size_gb:.1f} GB) into memory..."
            )
        QApplication.processEvents()

        try:
            from py2flamingo.visualization.session_manager import (
                find_stitched_stores,
                load_stitched_volume,
            )

            # Check if the metadata's store_path exists; if not, let user choose
            store_override = None
            meta_path = find_stitch_metadata(output_dir)
            if meta_path is not None:
                import json as _json

                _meta = _json.loads(meta_path.read_text())
                ref_store = output_dir / _meta.get("store_path", "")
                if not ref_store.exists():
                    candidates = find_stitched_stores(output_dir)
                    if not candidates:
                        progress.close()
                        QMessageBox.warning(
                            self,
                            "No Data Found",
                            f"No .ome.zarr, .ome.tif, or .ims files found in:"
                            f"\n{output_dir}",
                        )
                        return
                    elif len(candidates) == 1:
                        store_override = candidates[0]
                    else:
                        # Multiple files — let the user choose
                        progress.close()
                        items = [c.name for c in candidates]
                        from PyQt5.QtWidgets import QInputDialog

                        choice, ok = QInputDialog.getItem(
                            self,
                            "Choose Stitched Data",
                            f"Multiple stitched files found in:\n"
                            f"{output_dir.name}/\n\n"
                            f"Select which to load:",
                            items,
                            0,
                            False,
                        )
                        if not ok:
                            return
                        idx = items.index(choice)
                        store_override = candidates[idx]
                        # Re-show progress
                        progress.setLabelText(f"Loading {choice}...")
                        progress.show()
                        QApplication.processEvents()

            result = load_stitched_volume(output_dir, store_override=store_override)
            channels = result["channels"]

            if not channels:
                progress.close()
                QMessageBox.warning(
                    self,
                    "No Data Loaded",
                    "No channels were loaded from the stitching output.",
                )
                return

            n_ch = len(channels)
            ch_shape = channels[0]["volume"].shape
            progress.setLabelText(
                f"Adding {n_ch} channel(s) to viewer "
                f"({ch_shape[0]}x{ch_shape[1]}x{ch_shape[2]} voxels)..."
            )
            QApplication.processEvents()

            # Remove any legacy stitched napari layers from earlier versions
            self._remove_stitched_layers()

            # Load stitched volumes into voxel_storage so they flow through the
            # same transform pipeline (rotation + translation) as tile data and
            # save sessions.  This is the unified data path — all three sources
            # populate voxel_storage and render via get_display_volume_transformed.
            # The loader also updates last_stage_position, holder, and sliders
            # to the stitch center.
            ch_ids_loaded = self._load_stitched_into_voxel_storage(channels, metadata)

            if ch_ids_loaded:
                for ch_id in ch_ids_loaded:
                    self._enable_channel_controls(ch_id, True)

                # Render through the normal voxel_storage pipeline
                self._update_visualization()
                self._update_data_stats()
                self._update_channel_availability()
                self._auto_contrast_channels()
                self._update_plane_views()

            progress.close()

            if not ch_ids_loaded:
                # "Loaded 0 channel(s): []" under a "Data Loaded" heading is a
                # success message for a failure. Every channel was skipped —
                # say so, and say what was actually in the file.
                found = ", ".join(str(c.get("ch_id")) for c in channels) or "none"
                QMessageBox.warning(
                    self,
                    "Nothing Loaded",
                    f"The stitched data was read, but none of its channels "
                    f"could be placed in the viewer.\n\n"
                    f"Channels in the file: {found}\n"
                    f"From: {output_dir}\n\n"
                    "See the log for which channel was rejected and why.",
                )
                return

            QMessageBox.information(
                self,
                "Stitched Data Loaded",
                f"Loaded {len(ch_ids_loaded)} channel(s): {ch_ids_loaded}\n"
                f"from: {output_dir}",
            )

        except Exception as e:
            progress.close()
            self.logger.exception(f"Load stitched failed: {e}")
            QMessageBox.critical(
                self, "Load Error", f"Error loading stitched data:\n{e}"
            )

    def _load_stitched_into_voxel_storage(
        self, channels: list, metadata: Optional[dict] = None
    ) -> list:
        """Populate voxel_storage display cache with stitched volumes.

        Uses the same code path as save-session restore, so rotation and
        translation are handled by the existing
        voxel_storage.get_display_volume_transformed() pipeline.  Data is
        placed in the chamber centered at ``sample_region_center_um`` and
        the reference stage position is set to the stitch center so the
        virtual stage "matches" the acquisition position.

        Args:
            channels: List of dicts with keys ``ch_id``, ``volume``,
                ``origin_um`` (stage ZYX µm), ``voxel_size_um`` (ZYX µm).

        Returns:
            List of channel IDs that were successfully loaded.
        """
        from py2flamingo.visualization.session_manager import (
            downsample_to_voxel_grid,
        )

        if not self.voxel_storage or not channels:
            return []

        display_voxel_um = np.array(self.voxel_storage.config.display_voxel_size)
        dv_z, dv_y, dv_x = display_voxel_um
        display_dims = np.array(self.voxel_storage.display_dims)  # (Z, Y, X)

        # Sample region center ([X, Y, Z] order in config)
        sample_region = self._config.get("sample_chamber", {}).get(
            "sample_region_center_um", [6655, 7000, 19250]
        )
        sc_x, sc_y, sc_z = sample_region[0], sample_region[1], sample_region[2]
        chamber_origin = np.array(self.voxel_storage.config.chamber_origin)

        # WHICH stage position anchors the volume.
        #
        # A mosaic is painted in across MANY stage positions — the live view
        # shows exactly that during acquisition — so "the" acquisition position
        # has to be chosen, not read off. The choice is the stage position of
        # the volume's own geometric CENTRE: origin + extent/2. That is the
        # position at which the middle of the mosaic sat at the focal point, so
        # driving the stage back there re-centers the volume in the chamber,
        # matching what was painted live. Every other tile follows from the
        # rigid-body delta.
        #
        # This has to be the same point the volume is centered on below, or the
        # data is drawn in one place and anchored to another. `origin_um` read
        # literally is not always a stage coordinate: tile placement can negate
        # stage X, so the reported file carries origin_um.x = -8350 for a mosaic
        # spanning stage X 1.27-8.35 mm. acquired_center_xyz_um() undoes the
        # declared negation and returns a real stage coordinate.
        first = channels[0]
        o_z0, o_y0, o_x0 = first["origin_um"]
        v_z0, v_y0, v_x0 = first["voxel_size_um"]
        sh0 = first["volume"].shape
        acq_center0 = acquired_center_xyz_um(metadata, sh0, first["voxel_size_um"])
        if acq_center0 is not None:
            stitch_center_x_mm = acq_center0[0] / 1000
            stitch_center_y_mm = acq_center0[1] / 1000
            stitch_center_z_mm = acq_center0[2] / 1000
        else:
            stitch_center_x_mm = (o_x0 + sh0[2] * v_x0 / 2) / 1000
            stitch_center_y_mm = (o_y0 + sh0[1] * v_y0 / 2) / 1000
            stitch_center_z_mm = (o_z0 + sh0[0] * v_z0 / 2) / 1000

        # The rotation the sample was physically at. Falling back to the
        # viewer's CURRENT rotation (the old behavior) draws a volume acquired
        # at -147 deg as though it were acquired at whatever the stage happens
        # to read now — i.e. straight on.
        acq_r = acquired_angle_deg(metadata)
        current_r = acq_r if acq_r is not None else self.current_rotation.get("ry", 0.0)
        if acq_r is not None:
            self.logger.info(
                f"Stitched data was acquired at R={acq_r:.2f} deg; using that as "
                "the reference rotation"
            )

        # Clear voxel_storage and set the reference to the stitch center so
        # get_display_volume_transformed() puts data at sample_region_center
        # when the stage is at the stitch center.
        self.voxel_storage.clear()
        self.voxel_storage.set_reference_position(
            {
                "x": stitch_center_x_mm,
                "y": stitch_center_y_mm,
                "z": stitch_center_z_mm,
                "r": current_r,
            }
        )

        ch_ids_loaded: list = []
        _placement_logged: set = set()
        world_bbox_min = np.array([np.inf, np.inf, np.inf])
        world_bbox_max = np.array([-np.inf, -np.inf, -np.inf])

        for ch_info in channels:
            ch_id = _stitched_channel_slot(ch_info["ch_id"])
            volume = np.asarray(ch_info["volume"])
            voxel_um = np.asarray(ch_info["voxel_size_um"], dtype=float)

            if volume.size == 0:
                continue
            if ch_id not in self.voxel_storage.display_cache:
                self.logger.warning(
                    f"Stitched channel {ch_id} has no matching voxel_storage "
                    f"slot (num_channels={self.voxel_storage.num_channels}) — "
                    f"skipping"
                )
                continue

            # Resample to display voxel size.  Zoom factors < 1 downsample.
            # Use the memory-safe downsampler: it strided-decimates the uint16
            # volume before upcasting, so a huge native-resolution stitched
            # volume never needs a full-size float32 copy (which for a ~194 GB
            # uint16 volume would be a 377 GB allocation).
            zoom_factors = voxel_um / display_voxel_um
            resampled = downsample_to_voxel_grid(volume, zoom_factors)
            resampled = np.clip(resampled, 0, 65535).astype(np.uint16)

            # Transpose + flip the stitched volume into the per-microscope
            # oriented display frame, and get its world bbox (µm) ordered per
            # display axis. Legacy orientation => the old Z(always)/X(not-invert_x)
            # flips + (Z,Y,X) bbox, bit-for-bit. chamber_origin is already ordered
            # per display axis (voxel_storage_factory).
            # Placed at the focal point, ALWAYS — same convention as live tile
            # acquisition (tile_processing_worker: base_display =
            # sample_region_center, and the stage position enters only as
            # `pos - ref`). "Where it was acquired" is expressed by the
            # reference stage position, not by an absolute chamber coordinate:
            # return the stage to the acquisition position and the volume sits
            # centered, exactly as the live tiles did; move away and it slides
            # rigidly, clipping at the chamber edge.
            #
            # Feeding the acquired stage center in here instead double-counts
            # the offset. It also treats a stage coordinate as a chamber one —
            # for a mosaic acquired at stage Y 18.8 mm that puts 93% of the
            # volume outside a 14 mm chamber before the stage has moved at all.
            if ch_id not in _placement_logged:
                _placement_logged.add(ch_id)
                self.logger.info(
                    f"Stitched channel {ch_id}: placed at the focal point, "
                    f"anchored to the acquisition stage position "
                    f"(x={stitch_center_x_mm:.2f} y={stitch_center_y_mm:.2f} "
                    f"z={stitch_center_z_mm:.2f} mm, R={current_r:.1f} deg)"
                )

            resampled, world_min, world_max = orient_stitched_volume(
                resampled,
                volume.shape,
                voxel_um,
                (sc_x, sc_y, sc_z),
                self.voxel_storage.config.axis_orientation(),
            )

            # Corner in display voxel coordinates (lowest indices)
            corner = np.round((world_min - chamber_origin) / display_voxel_um).astype(
                int
            )

            # Clip against display_dims
            rs = np.array(resampled.shape)
            dst_start = np.maximum(corner, 0)
            dst_end = np.minimum(corner + rs, display_dims)
            src_start = dst_start - corner
            src_end = src_start + (dst_end - dst_start)

            if np.any(dst_end <= dst_start):
                self.logger.warning(
                    f"Stitched channel {ch_id} bbox entirely outside chamber "
                    f"({world_min} - {world_max}); skipping"
                )
                continue

            cache = self.voxel_storage.display_cache[ch_id]
            cache.fill(0)
            # Through the storage so an 8-bit cache rescales the raw counts
            # instead of wrapping them modulo 256.
            self.voxel_storage.store_display_volume(
                ch_id,
                resampled[
                    src_start[0] : src_end[0],
                    src_start[1] : src_end[1],
                    src_start[2] : src_end[2],
                ],
                dst=(
                    slice(dst_start[0], dst_end[0]),
                    slice(dst_start[1], dst_end[1]),
                    slice(dst_start[2], dst_end[2]),
                ),
            )

            # Mark as session-loaded so has_data() returns True and
            # display_dirty=False so the downsampler won't overwrite us.
            self.voxel_storage.display_dirty[ch_id] = False
            self.voxel_storage.channel_max_values[ch_id] = int(cache.max())
            self.voxel_storage._session_loaded_channels.add(ch_id)

            # Expand data_bounds to include this channel's world bbox
            world_bbox_min = np.minimum(world_bbox_min, world_min)
            world_bbox_max = np.maximum(world_bbox_max, world_max)

            ch_ids_loaded.append(ch_id)
            self.logger.info(
                f"Stitched channel {ch_id}: resampled to {resampled.shape}, "
                f"placed at display voxel corner {dst_start.tolist()}"
            )

        # Record overall data bounds
        if ch_ids_loaded and np.all(np.isfinite(world_bbox_min)):
            self.voxel_storage.data_bounds["min"] = world_bbox_min
            self.voxel_storage.data_bounds["max"] = world_bbox_max

        # Update the virtual stage/holder to match the stitch center so the
        # UI sliders and chamber visualization reflect the loaded data.
        self.last_stage_position = {
            "x": stitch_center_x_mm,
            "y": stitch_center_y_mm,
            "z": stitch_center_z_mm,
            "r": current_r,
        }
        self._update_sample_holder_position(
            stitch_center_x_mm, stitch_center_y_mm, stitch_center_z_mm
        )
        for axis_id, value in self.last_stage_position.items():
            if axis_id in self.position_sliders:
                slider = self.position_sliders[axis_id]
                edit = self.position_edits[axis_id]
                slider.blockSignals(True)
                slider.setValue(int(value * self._slider_scale))
                slider.blockSignals(False)
                decimals = slider.property("decimals") or 3
                edit.blockSignals(True)
                edit.setText(f"{value:.{decimals}f}")
                edit.blockSignals(False)

        self.logger.info(
            f"Loaded {len(ch_ids_loaded)} stitched channel(s) into voxel_storage; "
            f"reference stage = stitch center "
            f"X={stitch_center_x_mm:.3f} Y={stitch_center_y_mm:.3f} "
            f"Z={stitch_center_z_mm:.3f} R={current_r:.1f}"
        )
        return ch_ids_loaded

    def _remove_stitched_layers(self) -> None:
        """Remove any previously loaded stitched layers from the viewer."""
        if not self.viewer:
            return

        # Restore original channel_layers and disable controls
        if hasattr(self, "_original_channel_layers"):
            for ch_id, original_layer in self._original_channel_layers.items():
                self.channel_layers[ch_id] = original_layer
                self._enable_channel_controls(ch_id, False)
            self._original_channel_layers.clear()

        to_remove = [
            layer
            for layer in self.viewer.layers
            if getattr(layer, "metadata", {}).get("stitched")
        ]
        for layer in to_remove:
            self.logger.info(f"Removing previous stitched layer: {layer.name}")
            self.viewer.layers.remove(layer)

    def _on_settings_clicked(self) -> None:
        """Open the application settings dialog."""
        try:
            from py2flamingo.services.microscope_settings_service import (
                MicroscopeSettingsService,
            )
            from py2flamingo.views.dialogs.settings_dialog import SettingsDialog

            # Prefer the application's LIVE service. This dialog writes stage
            # limits, and stage limits are the only thing gating a stage move —
            # so it must act on the service the movement path actually reads,
            # not a private copy. A private copy built once (with a hardcoded
            # "n7" default, below) goes stale the moment the user connects to a
            # different scope, and then "correcting" the limits on screen saves
            # them into the wrong microscope's file.
            settings_service = None
            if self._configuration_service is not None:
                settings_service = getattr(
                    self._configuration_service, "microscope_settings", None
                )
            if settings_service is None:
                settings_service = getattr(self, "_settings_service", None)
            if settings_service is None:
                # Try to get microscope name from configuration service
                microscope_name = "n7"  # Default
                if self._configuration_service:
                    try:
                        name = self._configuration_service.get_microscope_name()
                        if name:
                            microscope_name = name
                    except Exception as e:
                        self.logger.debug(
                            f"Could not read microscope name from "
                            f"ConfigurationService, defaulting to {microscope_name!r}: {e}"
                        )

                # Create settings service (will use the microscope_settings directory)
                from pathlib import Path

                base_path = Path(
                    __file__
                ).parent.parent.parent.parent  # Go up to project root
                settings_service = MicroscopeSettingsService(microscope_name, base_path)
                self._settings_service = settings_service

            dialog = SettingsDialog(settings_service=settings_service, parent=self)

            if dialog.exec_():
                self.logger.info("Settings dialog accepted - settings saved")
                # Notify user if display settings changed (requires restart)
                settings = dialog.get_settings()
                if "display" in settings:
                    from PyQt5.QtWidgets import QMessageBox

                    QMessageBox.information(
                        self,
                        "Settings Saved",
                        "Display settings have been saved.\n\n"
                        "Note: Changes to storage voxel size or downsample factor "
                        "will take effect after restarting the application.",
                    )
        except Exception as e:
            self.logger.exception(f"Error opening settings dialog: {e}")
            from PyQt5.QtWidgets import QMessageBox

            QMessageBox.critical(self, "Error", f"Could not open settings dialog: {e}")

    # ========== Data Collection Controls ==========

    def _on_populate_toggled(self, checked: bool) -> None:
        """Handle populate from live view start/stop."""
        if not self.voxel_storage:
            self.logger.warning("No voxel storage - cannot populate")
            self.populate_btn.setChecked(False)
            return

        self._is_populating = checked
        if checked:
            self.populate_btn.setText("Stop Populating")
            self.logger.info("Started populating from live view")
            if hasattr(self, "_fusion_combo"):
                self._fusion_combo.setEnabled(False)
            # Start populate timer if not running
            if not hasattr(self, "_populate_timer"):
                self._populate_timer = QTimer()
                self._populate_timer.timeout.connect(self._on_populate_tick)
                self._populate_timer.setInterval(100)  # 10 Hz
            self._populate_timer.start()
        else:
            self.populate_btn.setText("Populate from Live")
            self.logger.info("Stopped populating from live view")
            if hasattr(self, "_fusion_combo"):
                self._fusion_combo.setEnabled(True)
            if hasattr(self, "_populate_timer"):
                self._populate_timer.stop()

    def _on_populate_tick(self) -> None:
        """Capture current frame and add to 3D volume."""
        if not getattr(self, "_is_populating", False) or not self.camera_controller:
            return

        # Don't populate during tile workflows - they write their own data
        if getattr(self, "_tile_workflow_active", False):
            return

        try:
            if not self.camera_controller.is_live_view_active():
                return

            if not self.movement_controller:
                return

            position = self.movement_controller.get_position()
            if position is None:
                return

            frame_data = self.camera_controller.get_latest_frame()
            if frame_data is None:
                return

            image, header, frame_num = frame_data

            # Detect active channel
            channel_id = self._detect_active_channel()
            if channel_id is None:
                return

            # Add frame to volume (include rotation for correct reference position)
            stage_pos = {
                "x": position.x,
                "y": position.y,
                "z": position.z,
                "r": position.r,
            }
            self.add_frame_to_volume(image, stage_pos, channel_id)

        except Exception as e:
            self.logger.debug(f"Populate tick error: {e}")

    def _detect_active_channel(self) -> Optional[int]:
        """Detect which channel is currently active.

        Returns the laser channel index (0–3) if any laser is on,
        otherwise channel 8 (the dedicated LED/brightfield channel)
        so LED data gets its own contrast controls and doesn't
        overwrite the 405nm fluorescence channel. Returns 0 only as
        a last-resort fallback when the laser/LED controller is
        unavailable.
        """
        if not self.laser_led_controller:
            return 0

        try:
            laser_states = self.laser_led_controller.get_laser_states()
            for ch_id, is_on in enumerate(laser_states[:4]):
                if is_on:
                    return ch_id
            return 8  # No laser on → LED / brightfield channel
        except Exception:
            return 0

    def _on_fusion_mode_changed(self, text: str) -> None:
        """Handle fusion mode dropdown change."""
        self.logger.info(f"Fusion mode changed to: {text}")
        # Update running tile worker if one exists
        if hasattr(self, "_tile_worker") and self._tile_worker:
            self._tile_worker._update_mode = text.lower()

    def _on_clear_data_clicked(self) -> None:
        """Clear all accumulated 3D data."""
        if not self.voxel_storage:
            self.logger.warning("No voxel storage - cannot clear data")
            return

        from PyQt5.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            self,
            "Clear Data",
            "Are you sure you want to clear all accumulated data?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self.voxel_storage.clear()
            self._remove_stitched_layers()
            self._update_visualization()
            if hasattr(self, "_move_data_to_focus_cb"):
                self._move_data_to_focus_cb.setChecked(False)
            # Uncheck all channel visibility checkboxes
            for cb in self.channel_checkboxes.values():
                cb.setChecked(False)
            self.logger.info("Cleared all visualization data")

    def clear_data_for_workflows(self):
        """Clear all data in preparation for tile workflows (no confirmation)."""
        if self.voxel_storage:
            self.voxel_storage.clear()
            self._remove_stitched_layers()
            self._update_visualization()
            if hasattr(self, "_move_data_to_focus_cb"):
                self._move_data_to_focus_cb.setChecked(False)
            # Reset channel controls to disabled (same as initial state).
            # _check_channel_availability() re-enables them when new data arrives
            # by checking `not checkbox.isEnabled()`. If we only uncheck without
            # disabling, the auto-enable logic never fires and layers stay invisible.
            for ch_id, cb in self.channel_checkboxes.items():
                cb.setChecked(False)
                cb.setEnabled(False)
                if ch_id in self.channel_contrast_sliders:
                    self.channel_contrast_sliders[ch_id].setEnabled(False)
                if ch_id in self.channel_min_spins:
                    self.channel_min_spins[ch_id].setEnabled(False)
                if ch_id in self.channel_max_spins:
                    self.channel_max_spins[ch_id].setEnabled(False)
            self.logger.info("Cleared visualization data for tile workflows")

        # Remove threshold mask layer if present
        if self.viewer:
            for layer in list(self.viewer.layers):
                if layer.name == "Threshold Mask":
                    self.viewer.layers.remove(layer)
                    self.logger.info("Removed threshold mask layer")
                    break

    def add_frame_to_volume(
        self,
        image: np.ndarray,
        stage_position_mm: dict,
        channel_id: int,
        timestamp: float = None,
        reference_position: dict = None,
    ) -> None:
        """
        Place a camera frame into the 3D voxel storage.

        All three axes (X, Y, Z) use stage position deltas from the reference
        position consistently. The focal plane is a 2D XY region at fixed
        chamber coordinates - no axis receives special treatment.

        Args:
            image: Camera image
            stage_position_mm: {'x': float, 'y': float, 'z': float} in mm
            channel_id: Channel index (0-3)
            timestamp: Optional timestamp in ms
            reference_position: Optional reference position for delta calculation.
                If provided, uses this instead of voxel_storage.reference_stage_position.
                This allows tile workflows to use deltas without enabling display transform.
        """
        if not self.voxel_storage:
            return

        try:
            import time as time_module

            if timestamp is None:
                timestamp = time_module.time() * 1000

            # Downsample image to storage resolution
            downsampled = self._downsample_for_storage(image)
            H, W = downsampled.shape

            # Generate pixel coordinate grid
            y_indices, x_indices = np.meshgrid(
                np.arange(H), np.arange(W), indexing="ij"
            )

            # World size per STORED pixel. effective_pixel_size_um is µm per
            # *camera* pixel (AOI-independent), but the stored frame is
            # downsampled to ~100px, so scale by original/stored dims:
            #   stored_px_um = effective_pixel_size_um * original_dim / stored_dim
            # Using the full-res pixel size directly shrank each tile ~20x
            # (isolated "pips on dice" instead of a connected mosaic).
            orig_h, orig_w = image.shape[:2]
            try:
                from py2flamingo.configs.config_loader import get_hardware_config

                base_px_um = get_hardware_config().image_pixel_size_um
                px_um_x = base_px_um * orig_w / W
                px_um_y = base_px_um * orig_h / H
            except Exception:
                px_um_x = 0.5182 * 1000 / W  # legacy full-frame fallback
                px_um_y = 0.5182 * 1000 / H

            # Convert to camera space (micrometers)
            camera_x = (x_indices - W / 2) * px_um_x
            camera_y = (y_indices - H / 2) * px_um_y

            # Stack into (N, 2) array
            camera_coords_2d = np.column_stack([camera_x.ravel(), camera_y.ravel()])

            # Get sample region center from config
            sample_center = self._config.get("sample_chamber", {}).get(
                "sample_region_center_um", [6655, 7000, 19250]
            )

            # Get reference position
            pos_x = stage_position_mm["x"]
            pos_y = stage_position_mm["y"]
            pos_z = stage_position_mm["z"]

            # Get reference position for delta calculation
            if reference_position is not None:
                # Use explicitly provided reference (for tile workflows)
                # This avoids setting voxel_storage.reference_stage_position,
                # which would enable display transform (causing double-delta)
                ref_x = reference_position["x"]
                ref_y = reference_position["y"]
                ref_z = reference_position["z"]
            elif self.voxel_storage.reference_stage_position is not None:
                # Use stored reference (for live view)
                ref_x = self.voxel_storage.reference_stage_position["x"]
                ref_y = self.voxel_storage.reference_stage_position["y"]
                ref_z = self.voxel_storage.reference_stage_position["z"]
            else:
                # First frame in live view - set reference in voxel_storage
                self.voxel_storage.set_reference_position(stage_position_mm)
                pos_r = stage_position_mm.get("r", 0.0)
                self.logger.info(
                    f"First frame - set reference position to "
                    f"({pos_x:.3f}, {pos_y:.3f}, {pos_z:.3f}, R={pos_r:.1f}°)"
                )
                ref_x = pos_x
                ref_y = pos_y
                ref_z = pos_z

            # Calculate stage delta from reference
            delta_x = pos_x - ref_x
            delta_y = pos_y - ref_y
            delta_z = pos_z - ref_z

            # Log delta values for debugging 3D distribution
            self.logger.debug(
                f"add_frame_to_volume: pos=({pos_x:.3f}, {pos_y:.3f}, {pos_z:.3f}), "
                f"ref=({ref_x:.3f}, {ref_y:.3f}, {ref_z:.3f}), "
                f"delta=({delta_x:.3f}, {delta_y:.3f}, {delta_z:.3f})"
            )

            # Storage position (ZYX order)
            base_z_um = sample_center[2]
            base_y_um = sample_center[1]
            base_x_um = sample_center[0]

            # Storage signs are OPPOSITE to display transform signs, so they cancel
            # at the capture position (tile appears centered at focal plane).
            # Display uses: [+dz, -dy, -dx(invert)/+dx(normal)]
            # Storage uses: [-dz, +dy, +dx(invert)/-dx(normal)]
            delta_x_storage = delta_x if self._invert_x else -delta_x

            world_center_um = np.array(
                [
                    base_z_um - delta_z * 1000,  # Z: negated (opposite of display +dz)
                    base_y_um + delta_y * 1000,  # Y: positive (opposite of display -dy)
                    base_x_um
                    + delta_x_storage * 1000,  # X: conditional (opposite of display)
                ]
            )

            # Log world center for debugging 3D placement
            self.logger.info(
                f"Frame placed at world_center_um (Z,Y,X): ({world_center_um[0]:.1f}, {world_center_um[1]:.1f}, {world_center_um[2]:.1f})"
            )

            # All pixels in a single frame are from the same optical slice —
            # use zero Z offset (Z depth comes from different frames in the stack)
            num_pixels = len(camera_coords_2d)
            z_offsets = np.zeros(num_pixels)

            # When invert_x, camera image X is mirrored relative to world X
            # (optics flip X). Negate camera X so pixels within each tile
            # have correct orientation. Inter-tile positioning (delta_x_storage)
            # is handled separately above.
            camera_x_offset = (
                -camera_coords_2d[:, 0] if self._invert_x else camera_coords_2d[:, 0]
            )
            camera_offsets_3d = np.column_stack(
                [z_offsets, camera_coords_2d[:, 1], camera_x_offset]
            )

            world_coords_3d = camera_offsets_3d + world_center_um
            values = downsampled.ravel()

            # Update voxel storage
            fusion_mode = "maximum"
            if hasattr(self, "_fusion_combo"):
                fusion_mode = self._fusion_combo.currentText().lower()
            self.voxel_storage.update_storage(
                channel_id=channel_id,
                world_coords=world_coords_3d,
                pixel_values=values,
                timestamp=timestamp,
                update_mode=fusion_mode,
            )

            # Auto-enable focal move mode now that data is present
            if (
                hasattr(self, "_move_data_to_focus_cb")
                and not self._move_data_to_focus_cb.isChecked()
            ):
                self._move_data_to_focus_cb.setChecked(True)

            # Trigger channel availability check
            if hasattr(self, "_channel_availability_timer"):
                self._channel_availability_timer.start()

            # Trigger debounced visualization update (suppress during tile workflows
            # to avoid expensive 3D transforms blocking the GUI thread mid-acquisition)
            if not getattr(self, "_tile_workflow_active", False):
                if hasattr(self, "_visualization_update_timer"):
                    self._visualization_update_timer.start()

        except Exception as e:
            self.logger.error(f"Error in add_frame_to_volume: {e}", exc_info=True)

    def _downsample_for_storage(self, image: np.ndarray) -> np.ndarray:
        """Downsample camera image to storage resolution."""
        from scipy.ndimage import zoom

        if image.ndim == 3:
            image = image[:, :, 0]

        # Calculate downsample factor (camera ~2000px to storage ~100px)
        target_size = 100
        current_size = max(image.shape)
        factor = target_size / current_size

        if factor < 1:
            return zoom(image, factor, order=1).astype(np.uint16)
        return image.astype(np.uint16)

        # Reset channel controls to disabled
        channels_config = self._config.get("channels", [])
        for ch_id in range(self._num_channels):
            cb = self.channel_checkboxes.get(ch_id)
            sl = self.channel_contrast_sliders.get(ch_id)
            ml = self.channel_min_spins.get(ch_id)
            xl = self.channel_max_spins.get(ch_id)
            if cb:
                cb.setEnabled(False)
                cb.setChecked(False)
                name = (
                    channels_config[ch_id].get("name", f"Ch {ch_id}")
                    if ch_id < len(channels_config)
                    else f"Ch {ch_id}"
                )
                cb.setToolTip(
                    f"{name} channel — No data loaded.\n"
                    "This channel will activate automatically when 3D volume data is received."
                )
            if sl:
                sl.setEnabled(False)
            if ml:
                ml.setEnabled(False)
            if xl:
                xl.setEnabled(False)

    # ========== 3D Viewer Integration ==========

    @property
    def holder_position(self):
        """Holder position in napari voxel coordinates (delegated to manager)."""
        return self._chamber_viz.holder_position

    @holder_position.setter
    def holder_position(self, value):
        self._chamber_viz.holder_position = value

    @property
    def current_rotation(self):
        """Current rotation state (delegated to manager)."""
        return self._chamber_viz.current_rotation

    @current_rotation.setter
    def current_rotation(self, value):
        self._chamber_viz.current_rotation = value

    @property
    def objective_xy_calibration(self):
        """Objective XY calibration (delegated to manager)."""
        return self._chamber_viz.objective_xy_calibration

    @objective_xy_calibration.setter
    def objective_xy_calibration(self, value):
        self._chamber_viz.objective_xy_calibration = value

    def _embed_3d_viewer(self) -> None:
        """Create and embed the napari 3D viewer (delegated to manager).

        Uses deferred setup: the napari viewport is embedded immediately so the
        window can display, while chamber geometry and data layers are populated
        on the next event loop iteration (~5s saved from blocking __init__).
        """
        self._chamber_viz._position_sliders = getattr(self, "position_sliders", None)
        self._chamber_viz._initial_stage_position = self.last_stage_position
        placeholder = getattr(self, "viewer_placeholder", None)

        # Set callback so we copy channel_layers once deferred setup completes
        self._chamber_viz._on_setup_complete = self._on_3d_viewer_ready

        self._chamber_viz.embed_viewer(placeholder, deferred_setup=True)
        # Viewer ref is available immediately (created in embed_viewer phase 1)
        self.viewer = self._chamber_viz.viewer
        if placeholder:
            self.viewer_placeholder = None

    def _on_3d_viewer_ready(self) -> None:
        """Called when deferred chamber + data layer setup is complete."""
        self.channel_layers = self._chamber_viz.channel_layers
        # Update plane overlays now that layers exist
        self._update_plane_overlays()
        self.logger.info("Deferred 3D viewer setup complete, channel layers ready")

    def _update_sample_holder_position(self, x_mm: float, y_mm: float, z_mm: float):
        """Update sample holder position (delegated to manager)."""
        self._chamber_viz.update_stage_geometry(x_mm, y_mm, z_mm)

    def reload_chamber_profile(self, yaml_path: str) -> bool:
        """Switch the 3D viewer's STEP chamber profile live (no restart).

        Delegates the layer rebuild to ChamberVisualizationManager, then
        re-applies the current stage position, rotation, and focus frame so
        the holder assembly and indicators land at the right place under the
        new chamber's transform.

        Args:
            yaml_path: Profile YAML, relative to src/py2flamingo/ or absolute.

        Returns:
            True if the new chamber profile loaded successfully.
        """
        if not getattr(self, "_chamber_viz", None):
            return False
        if not self._chamber_viz.reload_step_chamber(yaml_path):
            return False
        try:
            pos = self.last_stage_position or {}
            self._chamber_viz.update_stage_geometry(
                pos.get("x", 0.0), pos.get("y", 0.0), pos.get("z", 0.0)
            )
            self._chamber_viz.set_rotation(pos.get("r", 0.0))
            self._chamber_viz.update_focus_frame()
        except Exception as e:
            self.logger.warning(
                f"Re-applying stage geometry after chamber reload failed: {e}"
            )
        return True

    # ================================================================
    # Per-microscope re-init on connect
    # ================================================================

    def has_displayed_data(self) -> bool:
        """True if any 3D data is currently loaded/accumulated in the viewer."""
        try:
            if self.voxel_storage is not None:
                for ch in range(
                    int(self._config.get("display", {}).get("max_channels", 8))
                ):
                    if self.voxel_storage.has_data(ch):
                        return True
        except Exception:
            pass
        # Loaded stitched layers count as data even if the live store is empty.
        try:
            if self.viewer is not None:
                for layer in self.viewer.layers:
                    if str(getattr(layer, "name", "")).lower().startswith("stitched"):
                        return True
        except Exception:
            pass
        return False

    def note_data_microscope(self, name: Optional[str]) -> None:
        """Record which microscope the currently-shown data was collected on.

        ``None`` (metadata absent) falls back to the scope the viewer's
        orientation is currently built for.
        """
        self._data_microscope = name or self._active_microscope

    def on_microscope_connected(self, name: Optional[str]) -> None:
        """Handle connecting to microscope ``name``: re-init the viewer for its
        orientation, prompting first if data collected on another scope is loaded.

        Called after settings load (ScopeSettings.txt available). Guarded so a
        failure never blocks the connect flow.
        """
        try:
            action = plan_microscope_change(
                self._active_microscope, name, self.has_displayed_data()
            )
            if action == "none":
                return
            self.logger.info(
                "Microscope change: '%s' -> '%s' (data loaded=%s)",
                self._active_microscope,
                name,
                action == "ask",
            )
            if action == "reinit":
                self.reinit_for_microscope(name, reload_data=False)
                return

            # action == "ask": data collected on another scope is loaded.
            origin = self._data_microscope or "an unknown microscope"
            from PyQt5.QtWidgets import QMessageBox

            reply = QMessageBox.question(
                self,
                "Reload data for the connected microscope?",
                (
                    f"The 3D data currently in the viewer was collected on "
                    f"'{origin}'.\n\n"
                    f"You are connecting to '{name}', which may use a different "
                    f"sample / camera orientation.\n\n"
                    f"Reload the existing data and re-apply the correct "
                    f"transformation for '{name}'?\n\n"
                    f"  • Yes — reload + re-transform the data for '{name}'.\n"
                    f"  • No — discard it and start fresh for '{name}'."
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            self.reinit_for_microscope(name, reload_data=(reply == QMessageBox.Yes))
        except Exception as e:
            self.logger.error(f"on_microscope_connected failed: {e}", exc_info=True)

    def reinit_for_microscope(self, name: Optional[str], reload_data: bool) -> bool:
        """Rebuild the voxel storage + chamber overlay + camera for microscope
        ``name`` (its per-scope orientation), clearing current data. When
        ``reload_data`` and a stitched source is known, reload it under the new
        orientation. Guarded/best-effort; returns True on success."""
        try:
            from py2flamingo.visualization.voxel_storage_factory import (
                create_voxel_storage,
            )

            bundle = create_voxel_storage(microscope_name=name)
            if bundle is None:
                self.logger.warning(
                    "reinit_for_microscope: storage rebuild returned None"
                )
                return False

            # Remember a reloadable source before clearing.
            reload_src = None
            if reload_data and self._configuration_service is not None:
                try:
                    reload_src = self._configuration_service.get_stitched_data_path()
                except Exception:
                    reload_src = None

            # Clear current data + stitched layers.
            try:
                self.clear_data_for_workflows()
            except Exception as e:
                self.logger.debug(f"clear before reinit failed: {e}")

            # Swap in the new storage + config + orientation.
            self.voxel_storage = bundle.voxel_storage
            self._config = bundle.config
            self.coord_mapper = bundle.coord_mapper
            self._invert_x = bool(
                bundle.config.get("stage_control", {}).get("invert_x_default", False)
            )
            if getattr(self, "_chamber_viz", None) is not None:
                self._chamber_viz.voxel_storage = bundle.voxel_storage
                self._chamber_viz._config = bundle.config
                self._chamber_viz._invert_x = self._invert_x

            # Rebuild the chamber overlay (picks up the new orientation) + camera.
            yaml_path = (bundle.config.get("step_chamber", {}) or {}).get(
                "features_yaml"
            )
            if yaml_path is None and getattr(self, "_chamber_viz", None):
                overlay = getattr(self._chamber_viz, "step_overlay", None)
                yaml_path = (
                    str(getattr(overlay, "features_yaml_path", "") or "") or None
                )
            if yaml_path:
                self.reload_chamber_profile(yaml_path)
            try:
                if getattr(self, "_chamber_viz", None):
                    self._chamber_viz.reset_camera()
                    self._chamber_viz.ensure_layers_registered()
            except Exception as e:
                self.logger.debug(f"post-reinit chamber refresh failed: {e}")

            self._active_microscope = name or "default"
            self._data_microscope = None

            if reload_src:
                try:
                    self._load_stitched_from_path(reload_src)
                    self._data_microscope = self._active_microscope
                    self.logger.info(
                        "Reloaded stitched data for '%s' from %s",
                        self._active_microscope,
                        reload_src,
                    )
                except Exception as e:
                    self.logger.warning(f"Reload after reinit failed: {e}")

            self.logger.info(
                "Re-initialized 3D viewer for microscope '%s'", self._active_microscope
            )
            return True
        except Exception as e:
            self.logger.error(f"reinit_for_microscope failed: {e}", exc_info=True)
            return False

    def _process_pending_stage_update(self):
        """Process pending stage position update for 3D visualization.

        Called by the throttle timer (50ms interval / 20 FPS max) to avoid
        overwhelming the GUI with rapid position updates.
        """
        if self._pending_stage_update is None:
            self._stage_update_timer.stop()
            return

        # Pop pending position
        stage_pos = self._pending_stage_update
        self._pending_stage_update = None

        self.logger.debug(
            f"Stage update received: X={stage_pos['x']:.3f}, Y={stage_pos['y']:.3f}, "
            f"Z={stage_pos['z']:.3f}, R={stage_pos['r']:.1f}"
        )

        # During tile workflows, don't update last_stage_position from hardware -
        # _on_tile_zstack_frame() manages it based on workflow positions.
        # Also skip data layer updates since _update_visualization() handles that.
        if getattr(self, "_tile_workflow_active", False):
            # Still update geometry (holder position) but not data transforms
            self.logger.info("  Skipping data transform (tile workflow active)")
            self.current_rotation["ry"] = stage_pos.get("r", 0)
            self._update_sample_holder_position(
                stage_pos["x"], stage_pos["y"], stage_pos["z"]
            )
            return

        # Store last stage position (only when NOT in tile workflow)
        self.last_stage_position = stage_pos

        # Update rotation tracking
        self.current_rotation["ry"] = stage_pos.get("r", 0)

        # Update reference geometry (holder, extension, rotation indicator)
        self._update_sample_holder_position(
            stage_pos["x"], stage_pos["y"], stage_pos["z"]
        )

        # Update data layers with transformed volumes (data moves with stage)
        if not self.voxel_storage:
            self.logger.info("  Skipping data transform (no voxel_storage)")
            return

        # Skip expensive transforms while the first post-acquisition viz
        # update is pending — let _update_visualization() handle it instead.
        if getattr(self, "_viz_initial_pending", False):
            self.logger.info("  Skipping data transform (initial viz update pending)")
            return

        # Check if reference position is set (required for raw-data transform)
        if self.voxel_storage.reference_stage_position is None:
            # If stitched layers are present, still refresh the 2D plane views
            # so the stitched MIPs are rendered even without a reference position.
            has_stitched = any(
                layer.metadata.get("stitched") for layer in self.channel_layers.values()
            )
            if has_stitched:
                self._update_plane_views()
            else:
                self.logger.debug(
                    "  Skipping data transform (reference_stage_position not set)"
                )
            return

        # Get holder position for rotation center
        holder_pos_voxels = np.array(
            [
                self.holder_position["x"],
                self.holder_position["y"],
                self.holder_position["z"],
            ]
        )

        channels_updated = 0
        for ch_id in range(self.voxel_storage.num_channels):
            if not self.voxel_storage.has_data(ch_id):
                continue

            try:
                volume = self.voxel_storage.get_display_volume_transformed(
                    ch_id, stage_pos, holder_pos_voxels
                )

                if ch_id in self.channel_layers:
                    self.channel_layers[ch_id].data = np.array(volume)
                    channels_updated += 1

                    self.logger.debug(
                        f"Stage update: Channel {ch_id} - "
                        f"non-zero voxels: {np.count_nonzero(volume)}"
                    )
            except Exception as e:
                self.logger.error(
                    f"Stage update: Error transforming channel {ch_id}: {e}",
                    exc_info=True,
                )

        if channels_updated > 0:
            self.logger.info(
                f"  Updated {channels_updated} channel(s) with transformed data"
            )
            # Also update 2D plane views with the same transformed data
            self._update_plane_views()

    def _update_visualization(self) -> None:
        """Update the 3D visualization with latest data from voxel storage."""
        # During tile workflows, run transforms off the GUI thread to avoid
        # blocking frame buffer draining
        if getattr(self, "_tile_workflow_active", False):
            self._update_visualization_async()
            return

        if not self.viewer or not self.voxel_storage:
            return

        # Ensure channel_layers is populated — the deferred 3D setup may not
        # have called _on_3d_viewer_ready() yet, or the reference was lost.
        if not self.channel_layers and hasattr(self, "_chamber_viz"):
            viz_layers = self._chamber_viz.channel_layers
            if viz_layers:
                self.channel_layers = viz_layers
                self.logger.info(
                    f"Re-acquired channel_layers from chamber viz: "
                    f"{sorted(viz_layers.keys())}"
                )

        # Ensure all layers are registered with vispy canvas (fixes KeyError
        # when layers were added during deferred setup before canvas was ready)
        if hasattr(self, "_chamber_viz"):
            self._chamber_viz.ensure_layers_registered()

        self.logger.info(
            f"_update_visualization: starting (synchronous path), "
            f"num_channels={self.voxel_storage.num_channels}, "
            f"channel_layers={sorted(self.channel_layers.keys())}, "
            f"stage_pos={self.last_stage_position}"
        )

        try:
            channels_with_data = []
            for ch_id in range(self.voxel_storage.num_channels):
                if ch_id not in self.channel_layers:
                    continue

                if not self.voxel_storage.has_data(ch_id):
                    # Clear the layer if storage has no data (e.g., after Clear Data)
                    layer = self.channel_layers[ch_id]
                    try:
                        if layer.data is not None and np.any(layer.data):
                            layer.data = np.zeros_like(layer.data)
                            self.logger.info(f"Cleared display for channel {ch_id}")
                    except Exception:
                        pass
                    continue

                channels_with_data.append(ch_id)

                try:
                    # Use transformed volume if stage has moved from origin
                    if self.last_stage_position and any(
                        v != 0 for v in self.last_stage_position.values()
                    ):
                        holder_pos = np.array(
                            [
                                self.holder_position["x"],
                                self.holder_position["y"],
                                self.holder_position["z"],
                            ]
                        )
                        volume = self.voxel_storage.get_display_volume_transformed(
                            ch_id, self.last_stage_position, holder_pos
                        )
                    else:
                        volume = self.voxel_storage.get_display_volume(ch_id)

                    self.logger.info(
                        f"Channel {ch_id}: volume shape={volume.shape}, "
                        f"non-zero={np.count_nonzero(volume)}, "
                        f"max={volume.max()}"
                    )

                    # Force new array reference so napari detects the change
                    self.channel_layers[ch_id].data = np.array(volume)

                    # Auto-contrast if this is first data for channel
                    layer = self.channel_layers[ch_id]
                    if not getattr(layer, "_auto_contrast_applied", False):
                        self._auto_contrast_channels()
                        layer._auto_contrast_applied = True

                    self.logger.info(
                        f"  Layer {ch_id}: visible={layer.visible}, "
                        f"contrast_limits={layer.contrast_limits}, "
                        f"rendering={layer.rendering}, "
                        f"blending={layer.blending}"
                    )
                except Exception as e:
                    self.logger.error(
                        f"Error updating channel {ch_id} display: {e}",
                        exc_info=True,
                    )

            self.logger.info(
                f"_update_visualization: updated {len(channels_with_data)} "
                f"channels with data: {channels_with_data}"
            )

            # Update 2D plane views with MIP projections
            self._update_plane_views()
            # Refresh overlays (holder, objective markers) in 2D views
            self._update_plane_overlays()

            # Clear the pending flag so stage-driven transforms resume
            if getattr(self, "_viz_initial_pending", False):
                self._viz_initial_pending = False
                self.logger.info(
                    "Initial visualization complete, stage transforms enabled"
                )

        except Exception as e:
            self.logger.error(f"Error updating visualization: {e}", exc_info=True)
            # Clear the flag even on error to avoid permanently blocking stage transforms
            self._viz_initial_pending = False

    def _update_visualization_async(self):
        """Run visualization transforms in a background thread during tile workflows.

        Computes get_display_volume_transformed() off the GUI thread, then
        signals the GUI thread to apply the fast layer.data assignment.
        Skips if a previous background update is still running.
        """
        if self._viz_update_in_progress:
            self.logger.debug("Skipping viz update — previous still in progress")
            return
        if not self.viewer or not self.voxel_storage:
            return

        # Ensure channel_layers is populated
        if not self.channel_layers and hasattr(self, "_chamber_viz"):
            viz_layers = self._chamber_viz.channel_layers
            if viz_layers:
                self.channel_layers = viz_layers
                self.logger.info(
                    f"Re-acquired channel_layers (async): {sorted(viz_layers.keys())}"
                )

        # Capture current state (immutable snapshot for the thread)
        stage_pos = dict(self.last_stage_position) if self.last_stage_position else None
        holder_pos = np.array(
            [
                self.holder_position["x"],
                self.holder_position["y"],
                self.holder_position["z"],
            ]
        )
        channels_with_data = [
            ch_id
            for ch_id in range(self.voxel_storage.num_channels)
            if ch_id in self.channel_layers and self.voxel_storage.has_data(ch_id)
        ]
        if not channels_with_data:
            return

        self._viz_update_in_progress = True

        import threading

        def _compute():
            try:
                results = {}
                for ch_id in channels_with_data:
                    if stage_pos and any(v != 0 for v in stage_pos.values()):
                        vol = self.voxel_storage.get_display_volume_transformed(
                            ch_id, stage_pos, holder_pos
                        )
                    else:
                        vol = self.voxel_storage.get_display_volume(ch_id)
                    results[ch_id] = vol
                self._viz_results_ready.emit(results)
            except Exception as e:
                self.logger.error(f"Background viz update error: {e}", exc_info=True)
                self._viz_update_in_progress = False

        thread = threading.Thread(target=_compute, daemon=True, name="VizUpdate")
        thread.start()

    def _apply_visualization_results(self, results: dict):
        """Apply pre-computed visualization volumes to napari layers (GUI thread)."""
        try:
            for ch_id, volume in results.items():
                if ch_id in self.channel_layers:
                    self.logger.info(
                        f"Channel {ch_id}: volume shape={volume.shape}, "
                        f"non-zero={np.count_nonzero(volume)}, max={volume.max()}"
                    )
                    # Force new array reference so napari detects the change
                    self.channel_layers[ch_id].data = np.array(volume)

                    layer = self.channel_layers[ch_id]
                    if not getattr(layer, "_auto_contrast_applied", False):
                        self._auto_contrast_channels()
                        layer._auto_contrast_applied = True

            self._update_plane_views()
            self._update_plane_overlays()
        except Exception as e:
            self.logger.error(f"Error applying viz results: {e}", exc_info=True)
        finally:
            self._viz_update_in_progress = False

    # ========== Live View Control ==========

    def _on_live_view_toggle(self) -> None:
        """Toggle live view on/off."""
        if not self.camera_controller:
            self.logger.warning("No camera controller available")
            return

        try:
            if self._live_view_active:
                # Stop live view
                self.camera_controller.stop_live_view()
                self._live_view_active = False
                self.live_view_toggle_btn.setChecked(False)
                self.live_view_toggle_btn.setText("Start Live")
                self.live_view_toggle_btn.setStyleSheet(
                    f"QPushButton {{ background-color: {SUCCESS_COLOR}; color: white; "
                    f"font-weight: bold; padding: 6px 12px; font-size: 10pt; }}"
                )
                self.live_status_label.setText("Status: Idle")
                self.logger.info("Live view stopped")
            else:
                # Re-enable the selected light source before starting camera
                # (it was disabled when live view stopped previously)
                if hasattr(self, "laser_led_panel") and self.laser_led_panel:
                    self.laser_led_panel.restore_checked_illumination()

                # Start live view
                self.camera_controller.start_live_view()
                self._live_view_active = True
                self.live_view_toggle_btn.setChecked(True)
                self.live_view_toggle_btn.setText("Stop Live")
                self.live_view_toggle_btn.setStyleSheet(
                    f"QPushButton {{ background-color: {ERROR_COLOR}; color: white; "
                    f"font-weight: bold; padding: 6px 12px; font-size: 10pt; }}"
                )
                self.live_status_label.setText("Status: Streaming")
                self.logger.info("Live view started")
        except Exception as e:
            self.logger.error(f"Error toggling live view: {e}")

    def _update_live_view_state(self) -> None:
        """Update the live view button state based on camera controller state."""
        if not self.camera_controller:
            return

        try:
            is_live = self.camera_controller.state == CameraState.LIVE_VIEW
            self._live_view_active = is_live

            if is_live:
                self.live_view_toggle_btn.setChecked(True)
                self.live_view_toggle_btn.setText("Stop Live")
                self.live_view_toggle_btn.setStyleSheet(
                    f"QPushButton {{ background-color: {ERROR_COLOR}; color: white; "
                    f"font-weight: bold; padding: 6px 12px; font-size: 10pt; }}"
                )
                self.live_status_label.setText("Status: Streaming")
            else:
                self.live_view_toggle_btn.setChecked(False)
                self.live_view_toggle_btn.setText("Start Live")
                self.live_view_toggle_btn.setStyleSheet(
                    f"QPushButton {{ background-color: {SUCCESS_COLOR}; color: white; "
                    f"font-weight: bold; padding: 6px 12px; font-size: 10pt; }}"
                )
                self.live_status_label.setText("Status: Idle")
        except Exception as e:
            self.logger.error(f"Error updating live view state: {e}")

    def sync_ui_for_external_acquisition(self) -> None:
        """Resync live/LED controls when a workflow takes over the hardware.

        A workflow acquisition drives the camera and illumination in
        firmware (and turns the manual preview LED off) but sends no
        camera-state or light-source signals back to us. Without this, the
        Live button stays red ("Stop Live") and the LED control stays
        checked at its last percentage, both misrepresenting the hardware.

        This resyncs the GUI ONLY — no hardware commands are sent, so it
        cannot disturb the running acquisition's own illumination.
        """
        try:
            if (
                self.camera_controller
                and self.camera_controller.state == CameraState.LIVE_VIEW
            ):
                # GUI-only: set_state just flips the button via state_changed.
                self.camera_controller.set_state(CameraState.IDLE)
        except Exception:
            self.logger.debug("live-state resync failed", exc_info=True)
        try:
            if getattr(self, "laser_led_panel", None):
                self.laser_led_panel.reflect_light_sources_off()
        except Exception:
            self.logger.debug("LED resync failed", exc_info=True)

    def _update_zoom_display(self) -> None:
        """Update the zoom level display from napari viewer."""
        viewer = self._get_viewer()
        if viewer and hasattr(viewer, "camera"):
            zoom = viewer.camera.zoom
            self.zoom_label.setText(f"Zoom: {zoom:.2f}")
        else:
            self.zoom_label.setText("Zoom: --")

    def _on_reset_zoom_clicked(self) -> None:
        """Reset camera view to the per-microscope defaults (orientation + zoom)."""
        viewer = self._get_viewer()
        if viewer and hasattr(viewer, "camera"):
            viewer.reset_view()  # recenter/reset to napari's default orientation
            zoom = self._chamber_viz.default_camera_zoom()
            angles = self._chamber_viz.default_camera_angles()
            # Only pin a fixed viewpoint when the scope configured one; otherwise
            # keep napari's reset_view orientation (user perspective, mount on top).
            if angles is not None:
                viewer.camera.angles = angles
            viewer.camera.zoom = zoom
            self._update_zoom_display()
            self.logger.info(
                "Reset camera view (angles=%s, zoom=%s)",
                angles if angles is not None else "napari default",
                zoom,
            )

    def _update_info_displays(self) -> None:
        """Periodically update zoom, FPS, and data stats displays."""
        # Update zoom
        self._update_zoom_display()

        # Skip heavy stats during tile workflows and disk loading —
        # get_memory_usage() acquires the voxel storage lock which can
        # block the GUI thread and cause frame loss or lock contention
        if not getattr(self, "_tile_workflow_active", False) and not getattr(
            self, "_disk_load_active", False
        ):
            self._update_data_stats()

        # Update FPS from camera controller if live
        if self._live_view_active and self.camera_controller:
            fps = getattr(self.camera_controller, "_current_fps", None)
            if fps is not None:
                self.fps_label.setText(f"FPS: {fps:.1f}")
            else:
                self.fps_label.setText("FPS: --")
        elif not self._live_view_active:
            self.fps_label.setText("FPS: --")

    def _update_data_stats(self) -> None:
        """Update memory and voxel count labels from voxel storage."""
        if not self.voxel_storage:
            return

        try:
            stats = self.voxel_storage.get_memory_usage()
            suffix = " (8-bit)" if stats.get("memory_efficient") else ""
            if stats.get("storage_budget_exceeded"):
                suffix += " — LIMIT"
            self.memory_label.setText(f"Memory: {stats['total_mb']:.1f} MB{suffix}")
            voxels = stats["storage_voxels"]
            if voxels >= 1_000_000:
                self.voxel_label.setText(f"Voxels: {voxels/1_000_000:.1f}M")
            elif voxels >= 1_000:
                self.voxel_label.setText(f"Voxels: {voxels/1_000:.1f}K")
            else:
                self.voxel_label.setText(f"Voxels: {voxels:,}")
        except Exception as e:
            self.logger.debug(f"Error updating data stats: {e}")

    def _on_memory_efficient_changed(self, enabled: bool) -> None:
        """Handle Memory Efficient checkbox toggle.

        The 8-bit half applies immediately — every channel is rebuilt from the
        (still 16-bit) sparse store, so this is reversible without recollecting.
        The isotropic-grid half is picked up by the tile worker on the next
        run, since changing the grid would invalidate voxels already stored.
        """
        try:
            if not self.voxel_storage:
                return
            if not self.voxel_storage.set_memory_efficient(enabled):
                return

            # Only rebuild channels that have a sparse store to rebuild FROM.
            # Session-loaded and stitched channels exist only in the display
            # cache, which set_memory_efficient() has already converted.
            for ch_id in list(self.channel_layers):
                store = self.voxel_storage.storage_data.get(ch_id)
                if store is not None and not store.is_empty:
                    self.voxel_storage.downsample_to_display(ch_id, force=True)
            self._update_visualization()
            self._auto_contrast_channels()
            self._update_data_stats()

            mb = self.voxel_storage.display_bytes() / (1024 * 1024)
            self.logger.info(
                f"Memory Efficient {'ON' if enabled else 'OFF'}: display cache "
                f"now {mb:.0f} MB"
                + (
                    " — the isotropic storage grid applies from the next tile "
                    "collection"
                    if enabled
                    else ""
                )
            )
        except Exception as e:
            self.logger.error(f"Error toggling memory-efficient display: {e}")

    def _on_transform_quality_changed(self, fast_mode: bool) -> None:
        """Handle Fast Transform checkbox toggle."""
        try:
            from py2flamingo.visualization.coordinate_transforms import TransformQuality

            quality = TransformQuality.FAST if fast_mode else TransformQuality.QUALITY
            if self.voxel_storage:
                self.voxel_storage.transform_quality = quality
                # Trigger visualization update
                self._update_visualization()
            self.logger.info(f"Transform quality changed to: {quality.name}")
        except Exception as e:
            self.logger.error(f"Error changing transform quality: {e}")

    def _on_live_settings_clicked(self) -> None:
        """Open Live Display (image controls) window for advanced settings."""
        if self.image_controls_window:
            self.image_controls_window.show()
            self.image_controls_window.raise_()
        else:
            self.logger.info("Live View Settings clicked (window not available)")

    def _on_plane_click(self, plane: str, h_coord: float, v_coord: float) -> None:
        """Handle click-to-move from plane viewers.

        Two modes controlled by the "Move data to focus" checkbox:

        Focal mode (checked + focal point set):
          Moves the stage so that the clicked data point ends up at the focal plane.
          Formula: target = current + (focal - click)

        Direct mode (unchecked or no focal point):
          Moves the stage directly to the clicked coordinate.
        """
        if not self.movement_controller:
            return

        try:
            # Determine mode: focal (checkbox checked AND focal point available) vs direct
            use_focal = self._move_data_to_focus_cb.isChecked() and self._focal_point

            # Get current position to preserve unchanged axes
            current_pos = self.movement_controller.get_position()
            if not current_pos:
                self.logger.warning("Cannot get current position for plane click move")
                return

            # Import Position class
            from py2flamingo.models.microscope import Position

            if use_focal:
                # Focal mode: move stage so clicked data point ends up at focal plane
                # All axes: target = current + (focal - click)
                focal_x, focal_y_viz, focal_z = self._focal_point

                if plane == "xz":
                    target_x = current_pos.x + (focal_x - h_coord)
                    target_z = current_pos.z + (focal_z - v_coord)
                    target = Position(
                        x=target_x, y=current_pos.y, z=target_z, r=current_pos.r
                    )
                    self.logger.info(
                        f"Focal move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage X={target_x:.3f}, Z={target_z:.3f}"
                    )
                elif plane == "xy":
                    target_x = current_pos.x + (focal_x - h_coord)
                    target_y = current_pos.y + (focal_y_viz - v_coord)
                    target = Position(
                        x=target_x, y=target_y, z=current_pos.z, r=current_pos.r
                    )
                    self.logger.info(
                        f"Focal move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage X={target_x:.3f}, Y={target_y:.3f}"
                    )
                elif plane == "yz":
                    target_z = current_pos.z + (focal_z - h_coord)
                    target_y = current_pos.y + (focal_y_viz - v_coord)
                    target = Position(
                        x=current_pos.x, y=target_y, z=target_z, r=current_pos.r
                    )
                    self.logger.info(
                        f"Focal move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage Z={target_z:.3f}, Y={target_y:.3f}"
                    )
                else:
                    self.logger.warning(f"Unknown plane: {plane}")
                    return
            else:
                # Direct mode: move stage directly to clicked coordinate
                if plane == "xz":
                    # h=X, v=Z — Y unchanged
                    target = Position(
                        x=h_coord, y=current_pos.y, z=v_coord, r=current_pos.r
                    )
                    self.logger.info(
                        f"Direct move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage X={h_coord:.3f}, Z={v_coord:.3f}"
                    )
                elif plane == "xy":
                    # h=X, v=Y(viz) — Z unchanged; convert viz Y to stage Y
                    target_y = self._viz_y_to_stage_y(v_coord)
                    target = Position(
                        x=h_coord, y=target_y, z=current_pos.z, r=current_pos.r
                    )
                    self.logger.info(
                        f"Direct move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage X={h_coord:.3f}, Y={target_y:.3f}"
                    )
                elif plane == "yz":
                    # h=Z, v=Y(viz) — X unchanged; convert viz Y to stage Y
                    target_y = self._viz_y_to_stage_y(v_coord)
                    target = Position(
                        x=current_pos.x, y=target_y, z=h_coord, r=current_pos.r
                    )
                    self.logger.info(
                        f"Direct move: click=({h_coord:.2f},{v_coord:.2f}) → "
                        f"stage Z={h_coord:.3f}, Y={target_y:.3f}"
                    )
                else:
                    self.logger.warning(f"Unknown plane: {plane}")
                    return

            # Store computed target for stale check
            self._plane_stage_targets[plane] = target

            # Chamber-impact safety gate — click-to-move (especially focal mode,
            # which computes target = current + (focal - click)) can produce
            # very large jumps that have historically slammed the sample into
            # the chamber wall. Confirm with the user before dispatching.
            if not self._confirm_move_if_risky(target):
                return

            # Use move_to_position for multi-axis move (handles lock properly)
            self.movement_controller.position_controller.move_to_position(
                target, validate=True
            )

        except Exception as e:
            self.logger.error(f"Error moving from plane click: {e}")

    def _update_plane_views(self) -> None:
        """Update the MIP (Maximum Intensity Projection) plane views from voxel data.

        Supports multi-channel display with colormaps from Viewer Controls settings.
        Uses the transformed data from napari layers (if available) so that 2D planes
        show the same data position as the 3D viewer when the stage moves.
        Also handles stitched layers — their MIPs are resampled to display cache
        dimensions so they composite correctly with tile data MIPs.
        """
        if not self.voxel_storage:
            return

        try:
            # Determine target MIP dimensions from display cache (Z, Y, X)
            display_dims = tuple(self.voxel_storage.display_dims)
            target_xz = (display_dims[0], display_dims[2])  # (Z, X)
            target_xy = (display_dims[1], display_dims[2])  # (Y, X)
            target_yz = (display_dims[1], display_dims[0])  # (Y, Z) after transpose

            # Collect MIP data and settings for each channel
            xz_channel_mips: Dict[int, np.ndarray] = {}
            xy_channel_mips: Dict[int, np.ndarray] = {}
            yz_channel_mips: Dict[int, np.ndarray] = {}
            channel_settings: Dict[int, dict] = {}

            for ch_id in range(self._num_channels):
                # Prefer using napari layer data (already transformed with stage position)
                # over raw voxel storage data, so 2D planes match 3D viewer position.
                volume = None
                is_stitched = False
                if ch_id in self.channel_layers:
                    layer = self.channel_layers[ch_id]
                    if layer.metadata.get("stitched"):
                        is_stitched = True
                        layer_data = layer.data
                        if layer_data is not None and layer_data.size > 0:
                            volume = layer_data
                    else:
                        layer_data = layer.data
                        if layer_data is not None and np.any(layer_data):
                            volume = layer_data

                if volume is None and not is_stitched:
                    # Fallback to raw storage data (only for tile data)
                    if self.voxel_storage.has_data(ch_id):
                        volume = self.voxel_storage.get_display_volume(ch_id)

                if volume is None or volume.size == 0:
                    continue

                # Data is in (Z, Y, X) order - generate MIP projections
                # No data flips: raw projections preserve movement direction from 3D.
                # Y label inversion handled by v_axis_inverted=True on viewers.

                # XZ plane (top-down) - project along Y axis (axis 1)
                xz_mip = np.max(volume, axis=1)  # (Z, X)
                # XY plane (front view) - project along Z axis (axis 0)
                xy_mip = np.max(volume, axis=0)  # (Y, X)
                # YZ plane (side view) - project along X axis (axis 2)
                yz_mip = np.max(volume, axis=2).T  # (Y, Z)

                # For stitched data, resize MIPs to display cache dimensions so
                # they composite with tile data and fit the plane viewers.
                if is_stitched:
                    xz_mip = self._resize_mip_to_target(xz_mip, target_xz)
                    xy_mip = self._resize_mip_to_target(xy_mip, target_xy)
                    yz_mip = self._resize_mip_to_target(yz_mip, target_yz)

                xz_channel_mips[ch_id] = xz_mip
                xy_channel_mips[ch_id] = xy_mip
                yz_channel_mips[ch_id] = yz_mip

                # Get channel settings from napari layer or use defaults
                settings = {
                    "visible": True,
                    "colormap": "gray",
                    "contrast_min": 0,
                    "contrast_max": 65535,
                }

                if ch_id in self.channel_layers:
                    layer = self.channel_layers[ch_id]
                    if hasattr(layer, "visible"):
                        settings["visible"] = layer.visible
                    if hasattr(layer, "colormap") and hasattr(layer.colormap, "name"):
                        settings["colormap"] = layer.colormap.name
                    if hasattr(layer, "contrast_limits"):
                        limits = layer.contrast_limits
                        settings["contrast_min"] = int(limits[0])
                        settings["contrast_max"] = int(limits[1])

                channel_settings[ch_id] = settings

            # Update plane viewers with multi-channel data (empty dicts clear the display)
            self.xz_plane_viewer.set_multi_channel_mip(
                xz_channel_mips, channel_settings
            )
            self.xy_plane_viewer.set_multi_channel_mip(
                xy_channel_mips, channel_settings
            )
            self.yz_plane_viewer.set_multi_channel_mip(
                yz_channel_mips, channel_settings
            )

        except Exception as e:
            self.logger.error(f"Error updating plane views: {e}", exc_info=True)

    def _resize_mip_to_target(
        self, mip: np.ndarray, target_shape: Tuple[int, int]
    ) -> np.ndarray:
        """Resize a 2D MIP to target dimensions using scipy.ndimage.zoom.

        Preserves dtype and intensity range. Used to bring stitched-layer
        MIPs down to the display cache grid so they composite with tile MIPs.
        """
        if mip.shape == target_shape:
            return mip
        from scipy.ndimage import zoom

        zoom_factors = (
            target_shape[0] / mip.shape[0],
            target_shape[1] / mip.shape[1],
        )
        return zoom(mip, zoom_factors, order=1).astype(mip.dtype)

    def _stage_y_to_viz_y(self, stage_y: float) -> float:
        """Convert stage Y coordinate to visualization/chamber Y coordinate."""
        return (
            stage_y
            - self._chamber_viz.STAGE_Y_AT_OBJECTIVE
            + self._chamber_viz.OBJECTIVE_CHAMBER_Y_MM
        )

    def _viz_y_to_stage_y(self, viz_y: float) -> float:
        """Convert visualization/chamber Y coordinate to stage Y coordinate."""
        return (
            viz_y
            + self._chamber_viz.STAGE_Y_AT_OBJECTIVE
            - self._chamber_viz.OBJECTIVE_CHAMBER_Y_MM
        )

    def _update_plane_overlays(self) -> None:
        """Update overlay positions on all plane viewers."""
        if not self.viewer:
            return

        try:
            # Get current stage position from movement controller
            if self.movement_controller:
                pos = self.movement_controller.get_position()
                if pos:
                    x, y, z = pos.x, pos.y, pos.z
                    viz_y = self._stage_y_to_viz_y(y)

                    # Update holder position on each plane
                    self.xz_plane_viewer.set_holder_position(x, z)
                    self.xy_plane_viewer.set_holder_position(x, viz_y)
                    self.yz_plane_viewer.set_holder_position(z, viz_y)

            # Get objective position and focal point from calibration
            stage_config = self._config.get("stage_control", {})
            obj_z_wall = stage_config.get("z_range_mm", [12.5, 26])[0]

            # Objective Y is always at its fixed chamber position (matches 3D view)
            obj_y_viz = (
                self._chamber_viz.OBJECTIVE_CHAMBER_Y_MM
            )  # 7.0mm in chamber coords

            cal = self.objective_xy_calibration
            if cal:
                obj_x = cal["x"]
                focal_z = cal["z"]  # Z where objective focuses (data capture depth)
            else:
                # Fallback to defaults
                obj_x = (
                    stage_config.get("x_range_mm", [1, 12.31])[0]
                    + stage_config.get("x_range_mm", [1, 12.31])[1]
                ) / 2
                focal_z = obj_z_wall  # No calibration, assume wall position

            # Store focal point for click-to-move calculations
            self._focal_point = (obj_x, obj_y_viz, focal_z)

            # Objective position: circle in XY (front view), line in XZ/YZ (side views)
            self.xz_plane_viewer.set_objective_position(obj_x, obj_z_wall)
            self.xy_plane_viewer.set_objective_position(obj_x, obj_y_viz)
            self.yz_plane_viewer.set_objective_position(obj_z_wall, obj_y_viz)

            # Focal plane lines = where data is captured (cyan dashed, at cal Z)
            self.xz_plane_viewer.set_focal_plane_position(
                focal_z
            )  # horizontal at focal Z
            self.xy_plane_viewer.set_focal_plane_position(
                obj_y_viz
            )  # horizontal at obj Y
            self.yz_plane_viewer.set_focal_plane_position(
                focal_z
            )  # vertical at focal Z

        except Exception as e:
            self.logger.error(f"Error updating plane overlays: {e}")

    def _check_and_mark_targets_stale(self, x: float, y: float, z: float) -> None:
        """Check if stage has reached computed target positions and mark targets as stale.

        Compares current stage position against the computed stage targets from
        _on_plane_click, not the raw click positions (which are in view coords).

        Args:
            x: Current X position in mm
            y: Current Y position in mm (stage coords)
            z: Current Z position in mm
        """
        threshold = 0.05  # 50 microns tolerance

        for plane, viewer in [
            ("xz", self.xz_plane_viewer),
            ("xy", self.xy_plane_viewer),
            ("yz", self.yz_plane_viewer),
        ]:
            if not (viewer._target_pos and viewer._target_active):
                continue
            stage_target = self._plane_stage_targets.get(plane)
            if not stage_target:
                continue
            if (
                abs(x - stage_target.x) < threshold
                and abs(y - stage_target.y) < threshold
                and abs(z - stage_target.z) < threshold
            ):
                viewer.set_target_stale()

    # ========== Public Methods ==========

    def update_workflow_progress(
        self, status: str, progress: int, time_remaining=None
    ) -> None:
        """
        Update workflow progress display.

        Args:
            status: Status text (e.g., "Running Step 3 of 10")
            progress: Progress percentage (0-100)
            time_remaining: Time remaining string (e.g., "02:30 remaining
                (Done at ~14:07)"). Pass ``None`` to leave the existing
                value alone -- useful for callers that drive the bar
                from a different signal than the ETA source. The label is
                throttled to update at most once every 2 s to reduce flicker.
        """
        self.workflow_status_label.setText(f"Workflow: {status}")
        self.workflow_progress_bar.setValue(progress)
        if time_remaining is not None:
            # The ETA refines on every tick and visually flickers, so throttle
            # the label to at most once every 2 s. Always update on the very
            # first tick and at completion so it never shows a stale/placeholder
            # value. (Status + progress bar still update every call.)
            now = time.monotonic()
            last = getattr(self, "_eta_label_last_update", 0.0)
            if last == 0.0 or progress >= 100 or (now - last) >= 2.0:
                self.time_remaining_label.setText(time_remaining)
                self._eta_label_last_update = now

    # ========== Window Events ==========

    def showEvent(self, event: QShowEvent) -> None:
        """Handle window show event - restore geometry and dialog state on first show."""
        super().showEvent(event)

        # Restore geometry on first show
        if not self._geometry_restored and self._geometry_manager:
            self._geometry_manager.restore_geometry("SampleView", self)
            self._geometry_restored = True
            self.logger.info("Restored SampleView geometry")

        # Restore dialog state on first show
        if not self._dialog_state_restored and self._geometry_manager:
            self._restore_dialog_state()
            self._dialog_state_restored = True

        # Load laser powers from hardware (every time window is shown)
        if self.laser_led_controller:
            self.logger.info("Loading laser powers from hardware...")
            self.laser_led_controller.load_laser_powers_from_hardware()

    def hideEvent(self, event: QHideEvent) -> None:
        """Handle window hide event - save geometry and dialog state when hidden."""
        # Save geometry and dialog state when hiding
        if self._geometry_manager:
            self._geometry_manager.save_geometry("SampleView", self)
            self._save_dialog_state()
            self._geometry_manager.save_all()
            self.logger.debug("Saved SampleView geometry and dialog state on hide")

        super().hideEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Handle window close event - save geometry and dialog state."""
        # Stop tile processing worker if running
        self._stop_tile_worker()

        # Save geometry and dialog state
        if self._geometry_manager:
            self._geometry_manager.save_geometry("SampleView", self)
            self._save_dialog_state()
            self._geometry_manager.save_all()
            self.logger.info("Saved SampleView geometry and dialog state")

        event.accept()

    # ========== Dialog State Persistence ==========

    def _save_dialog_state(self) -> None:
        """Save dialog state (display settings and illumination selections) for persistence.

        Saves:
        - Display settings: colormap, auto-scale, intensity min/max
        - Illumination selections: laser/LED checkboxes, LED color, LED intensity, light path

        Does NOT save (these are reset or loaded from hardware):
        - Stage positions (loaded from current hardware state)
        - Laser power values (loaded from hardware)
        - "Populate from live" checkbox (always starts unchecked)
        - 3D view camera position (always resets)
        """
        if not self._geometry_manager:
            return

        state = {}

        # Display settings
        state["colormap"] = self.colormap_combo.currentText()
        state["auto_scale"] = self.auto_scale_checkbox.isChecked()
        state["intensity_min"] = self.min_intensity_spinbox.value()
        state["intensity_max"] = self.max_intensity_spinbox.value()

        # Illumination selections from the laser/LED panel
        if hasattr(self, "laser_led_panel") and self.laser_led_panel:
            state["illumination"] = (
                self.laser_led_panel.get_illumination_selection_state()
            )

        self._geometry_manager.save_dialog_state("SampleView", state)
        self.logger.debug(
            f"Saved dialog state: colormap={state['colormap']}, "
            f"auto_scale={state['auto_scale']}, "
            f"intensity={state['intensity_min']}-{state['intensity_max']}"
        )

    def _restore_dialog_state(self) -> None:
        """Restore dialog state (display settings and illumination selections) from persistence.

        Restores:
        - Display settings: colormap, auto-scale, intensity min/max
        - Illumination selections: laser/LED checkboxes, LED color, LED intensity, light path

        Does NOT restore (intentionally):
        - Stage positions (current hardware state is used)
        - Laser power values (loaded from hardware separately)
        - "Populate from live" checkbox (always starts unchecked)
        - 3D view camera position (always starts in reset position)
        """
        if not self._geometry_manager:
            return

        state = self._geometry_manager.restore_dialog_state("SampleView")
        if not state:
            self.logger.debug("No saved dialog state to restore")
            return

        # Restore display settings (block signals to prevent side effects)
        if "colormap" in state:
            self.colormap_combo.blockSignals(True)
            self.colormap_combo.setCurrentText(state["colormap"])
            self._colormap = state["colormap"]
            self.colormap_combo.blockSignals(False)

        if "auto_scale" in state:
            self.auto_scale_checkbox.blockSignals(True)
            self.auto_scale_checkbox.setChecked(state["auto_scale"])
            self._auto_scale = state["auto_scale"]
            self.auto_scale_checkbox.blockSignals(False)

            # Enable/disable intensity controls based on auto-scale
            manual_enabled = not state["auto_scale"]
            self.min_intensity_spinbox.setEnabled(manual_enabled)
            self.max_intensity_spinbox.setEnabled(manual_enabled)
            self.range_slider.setEnabled(manual_enabled)

        if "intensity_min" in state and "intensity_max" in state:
            self.min_intensity_spinbox.blockSignals(True)
            self.max_intensity_spinbox.blockSignals(True)
            self.range_slider.blockSignals(True)

            self._intensity_min = state["intensity_min"]
            self._intensity_max = state["intensity_max"]
            self.min_intensity_spinbox.setValue(state["intensity_min"])
            self.max_intensity_spinbox.setValue(state["intensity_max"])
            self.range_slider.setValue((state["intensity_min"], state["intensity_max"]))

            self.min_intensity_spinbox.blockSignals(False)
            self.max_intensity_spinbox.blockSignals(False)
            self.range_slider.blockSignals(False)

        # Restore illumination selections
        if (
            "illumination" in state
            and hasattr(self, "laser_led_panel")
            and self.laser_led_panel
        ):
            self.laser_led_panel.restore_illumination_selection_state(
                state["illumination"]
            )

        self.logger.info(
            f"Restored dialog state: colormap={state.get('colormap')}, "
            f"auto_scale={state.get('auto_scale')}, "
            f"intensity={state.get('intensity_min')}-{state.get('intensity_max')}"
        )

    # ========== Acquisition Lock / Motion Controls ==========

    def _apply_stage_control_state(self) -> None:
        """Enable position controls only when idle, connected and unlocked.

        Position sliders/edits are enabled only when all three hold: connected,
        not acquisition-locked, and not mid-motion. Centralizing this keeps the
        three independent sources (connection, acquisition lock, stage motion)
        from clobbering each other.
        """
        enabled = (
            self._connected and not self._acquisition_locked and not self._stage_moving
        )
        if hasattr(self, "position_sliders"):
            for slider in self.position_sliders.values():
                slider.setEnabled(enabled)
        if hasattr(self, "position_edits"):
            for edit in self.position_edits.values():
                edit.setEnabled(enabled)
        self._update_motion_indicator()

    def _update_motion_indicator(self) -> None:
        """Show a 'stage moving' cue on the Position Sliders group box."""
        group = getattr(self, "_position_sliders_group", None)
        if group is None:
            return
        base = getattr(self, "_position_sliders_title", "Position Sliders")
        if self._stage_moving:
            group.setTitle(f"{base} — ⟳ Stage moving…")
            group.setStyleSheet(
                "QGroupBox::title { color: #d17a00; font-weight: bold; }"
            )
        else:
            group.setTitle(base)
            group.setStyleSheet("")

    def _on_stage_motion_started(self, axis_name: str = "") -> None:
        """Stage started moving — gray out position controls."""
        self._stage_moving = True
        self._apply_stage_control_state()

    def _on_stage_motion_stopped(self, axis_name: str = "") -> None:
        """Stage stopped — re-enable position controls if otherwise allowed."""
        self._stage_moving = False
        self._apply_stage_control_state()

    def set_stage_controls_enabled(self, enabled: bool) -> None:
        """Enable or disable stage movement controls.

        Called during acquisition processes (e.g., LED 2D Overview scan) to prevent
        accidental stage movements that could interfere with the acquisition.

        This only affects stage position controls - visualization and display
        controls remain enabled.

        Args:
            enabled: True to enable controls, False to disable
        """
        self.logger.info(
            f"Stage controls {'enabled' if enabled else 'disabled'} (acquisition lock)"
        )

        self._acquisition_locked = not enabled
        self._apply_stage_control_state()

        # Disable/enable illumination controls during acquisition
        # (acquisition controls the LED, user shouldn't change it)
        if hasattr(self, "laser_led_panel") and self.laser_led_panel:
            self.laser_led_panel.setEnabled(enabled)

    def set_connection_state(self, connected: bool) -> None:
        """Enable or disable controls based on microscope connection state.

        When not connected, stage controls, illumination controls, and live view
        are disabled. Visualization controls (3D view, channel toggles, contrast,
        data load/save) remain enabled so users can work with saved datasets.

        Args:
            connected: True if connected to microscope, False otherwise
        """
        self.logger.info(
            f"Connection state: {'connected' if connected else 'not connected'}"
        )

        self._connected = connected

        # Update connection status indicator
        if hasattr(self, "_connection_status_label"):
            if connected:
                self._connection_status_label.setText("Connected")
                self._connection_status_label.setStyleSheet(
                    f"color: {SUCCESS_COLOR}; font-size: 9pt; font-weight: bold;"
                )
            else:
                self._connection_status_label.setText("Not connected")
                self._connection_status_label.setStyleSheet(
                    "color: gray; font-size: 9pt; font-style: italic;"
                )

        # Stage position controls (also gated by acquisition lock / motion)
        self._apply_stage_control_state()

        # Illumination controls
        if hasattr(self, "laser_led_panel") and self.laser_led_panel:
            self.laser_led_panel.setEnabled(connected)

        # Live View toggle — requires connection
        if hasattr(self, "live_view_toggle_btn"):
            self.live_view_toggle_btn.setEnabled(connected)

    # ========== Tile Workflow Integration ==========

    def prepare_for_tile_workflows(self, tile_info: list, local_path: str = None):
        """Prepare Sample View to receive tile workflow Z-stacks.

        Args:
            tile_info: List of dicts with tile positions and Z-ranges
                      Each dict has keys: x, y, z_min, z_max, filename
            local_path: Local filesystem path for disk-based tile loading.
                       If set, completed tiles are read from disk instead of
                       intercepting live camera frames.
        """
        self._tile_workflow_active = True
        self._expected_tiles = tile_info
        self._tile_buffers_submitted = {}  # Track which tiles have been submitted
        self._current_tile_buffer = (
            None  # Not used by disk path, but kept for _on_tile_zstack_frame safety
        )
        self._tile_reference_set = False  # Set reference on first tile frame
        self._tile_reference_position = None
        self._tile_local_path = local_path

        # Disable Populate from Live during tile workflows to prevent interference
        if getattr(self, "_is_populating", False):
            self._was_populating_before_workflow = True
            self.populate_btn.setChecked(False)  # This triggers _on_populate_toggled
            self.logger.info("Disabled Populate from Live for tile workflow")
        else:
            self._was_populating_before_workflow = False

        # Disable the populate button and fusion combo during tile workflows
        if hasattr(self, "populate_btn"):
            self.populate_btn.setEnabled(False)
            self.populate_btn.setToolTip("Disabled during tile workflow")
        if hasattr(self, "_fusion_combo"):
            self._fusion_combo.setEnabled(False)

        # Uncheck LED (RGB) if the workflow uses lasers, not LED.
        if hasattr(self, "laser_led_panel") and self.laser_led_panel:
            channels_in_use = set()
            for ti in tile_info:
                for ch in ti.get("channels", []):
                    channels_in_use.add(ch)
            if channels_in_use:
                led_radio = getattr(self.laser_led_panel, "_led_radio", None)
                if led_radio and led_radio.isChecked():
                    led_radio.setChecked(False)
                    self.logger.info(
                        "Unchecked LED (RGB) — workflow uses laser channels"
                    )

        # Start background tile processing worker
        self._start_tile_worker()

        self.logger.info(
            f"Sample View: Prepared to receive {len(tile_info)} tile workflows"
        )

    def load_completed_tile(self, workflow_path: str) -> None:
        """Load a just-completed tile's data from disk into voxel storage.

        Called per-tile as each workflow finishes during acquisition.
        Reads .raw files from the save directory specified in the workflow file,
        then submits to TileProcessingWorker for background processing.

        Args:
            workflow_path: Path to the completed workflow file.
        """
        from py2flamingo.utils.tile_workflow_parser import (
            parse_workflow_position,
            read_save_directory_from_workflow,
        )
        from py2flamingo.visualization.disk_tile_loader import (
            load_tile_to_buffer,
            parse_tile_folder,
        )

        try:
            # 1. Parse workflow file for save directory
            wf_path = Path(workflow_path)
            save_drive, save_dir = read_save_directory_from_workflow(wf_path)

            if not save_dir:
                self.logger.warning(f"No save directory in workflow: {wf_path.name}")
                return

            # 2. Resolve local path (handles firmware timestamp prefix)
            tile_folder = self._resolve_tile_folder(save_drive, save_dir)
            if not tile_folder:
                return

            # 3. Parse tile metadata and find .raw files
            tile_info = parse_tile_folder(tile_folder)
            if not tile_info:
                return

            # 4. Set reference position from first tile
            if not self._tile_reference_set:
                z_mid = (tile_info.z_min + tile_info.z_max) / 2.0
                # Extract rotation from workflow filename (e.g. R-186)
                wf_pos = parse_workflow_position(wf_path)
                ref_r = (
                    wf_pos["r"] if wf_pos else self.last_stage_position.get("r", 0.0)
                )
                ref_pos = {
                    "x": tile_info.x,
                    "y": tile_info.y,
                    "z": z_mid,
                    "r": ref_r,
                }
                self.voxel_storage.set_reference_position(ref_pos)
                self._tile_reference_position = ref_pos
                self._tile_reference_set = True

            # 5. Load raw files and submit to worker
            buffer = load_tile_to_buffer(tile_info, self._tile_reference_position)
            if buffer and buffer.frame_count > 0:
                if hasattr(self, "_tile_worker") and self._tile_worker:
                    self._tile_worker.submit_tile(buffer)
                    self._tile_buffers_submitted[buffer.tile_key] = True
                    self.logger.info(
                        f"Submitted disk tile {buffer.tile_key} "
                        f"({buffer.frame_count} frames)"
                    )
                else:
                    self.logger.warning("Tile worker not available, cannot submit tile")
            else:
                self.logger.warning(f"No frames loaded from {tile_folder.name}")

        except Exception as e:
            self.logger.error(
                f"Failed to load completed tile from {workflow_path}: {e}",
                exc_info=True,
            )

    def _resolve_tile_folder(self, save_drive: str, save_dir: str) -> Optional[Path]:
        """Resolve a tile folder path from workflow save settings.

        Maps the server's save drive + directory to a local filesystem path
        using the local_path configured via the Save Panel.

        Args:
            save_drive: Server drive letter (e.g. "G:\\")
            save_dir: Relative save directory (e.g. "CTLSM1\\Test_2026-03-06_X4.88_Y17.63")

        Returns:
            Local Path to tile folder, or None if not resolvable.
        """
        local_path = getattr(self, "_tile_local_path", None)
        if not local_path:
            self.logger.warning(
                "No local path configured — cannot resolve tile folder from disk. "
                "Use 'Load Raw Data' button after acquisition to load manually."
            )
            return None

        # save_dir is relative to the drive root, e.g. "CTLSM1\subdir\X4.88_Y17.63"
        # local_path maps to the drive root, e.g. "/mnt/data" maps to "G:\"
        # So the tile folder is local_path / save_dir
        #
        # Normalize Windows backslashes to forward slashes for Path
        normalized_dir = save_dir.replace("\\", "/")
        tile_folder = Path(local_path) / normalized_dir

        if tile_folder.exists():
            self.logger.debug(
                f"Resolved tile folder: {save_drive}/{save_dir} → {tile_folder}"
            )
            return tile_folder

        # Firmware prepends a timestamp (YYYYMMDD_HHMMSS_) to the directory name.
        # Search for the timestamped version in the parent directory.
        parent = tile_folder.parent
        dir_name = tile_folder.name
        if parent.exists():
            candidates = sorted(
                parent.glob(f"*_{dir_name}"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                tile_folder = candidates[0]
                self.logger.info(f"Found timestamped tile folder: {tile_folder.name}")
                return tile_folder

        self.logger.warning(
            f"Tile folder not found: tried {tile_folder} "
            f"and *_{dir_name} glob in {parent}"
        )
        return None

    def finish_tile_workflows(self):
        """Mark tile workflows as complete and restore UI state.

        Call this when all tile workflows have finished to:
        - Wait for all tiles to finish processing
        - Log completeness report
        - Re-enable Populate from Live button
        - Trigger final visualization update to show last tile
        """
        self._tile_workflow_active = False

        # Suppress stage-driven data transforms until the first viz update
        # completes.  Without this, the 50 ms stage timer fires before the
        # 500 ms viz timer and calls get_display_volume_transformed() on the
        # GUI thread — with 30 tiles the downsample alone takes 3+ minutes,
        # freezing the UI.
        self._viz_initial_pending = True

        # Wait for background worker to finish processing all tiles
        if hasattr(self, "_tile_worker") and self._tile_worker:
            self.logger.info("Waiting for tile processing worker to finish...")
            idle = self._tile_worker.wait_for_idle(timeout_ms=120000)
            if not idle:
                self.logger.warning(
                    "Tile processing worker did not finish within 120s timeout"
                )
            else:
                self.logger.info(
                    f"Tile processing worker idle. "
                    f"Processed {self._tile_worker.tiles_processed} tiles."
                )

            # Log per-tile per-channel completeness report from worker stats
            tile_channel_counts = self._tile_worker.channel_frame_counts
            if tile_channel_counts:
                all_channels = set()
                tile_keys_set = set()
                for tk, ch in tile_channel_counts:
                    all_channels.add(ch)
                    tile_keys_set.add(tk)
                all_channels = sorted(all_channels)
                tile_keys = sorted(tile_keys_set)

                for tk in tile_keys:
                    parts = []
                    for ch in all_channels:
                        count = tile_channel_counts.get((tk, ch), 0)
                        parts.append(f"Ch{ch}={count}")
                    self.logger.info(
                        f"  Tile ({tk[0]:.2f}, {tk[1]:.2f}): {', '.join(parts)}"
                    )

        # Stop the background worker thread
        self._stop_tile_worker()

        tiles_submitted = len(getattr(self, "_tile_buffers_submitted", {}))
        self.logger.info(
            f"Sample View: Tile workflows finished. "
            f"Submitted {tiles_submitted} tiles."
        )

        # Enable channel controls for channels that now have data
        self._update_channel_availability()

        # Trigger final visualization update to show the last tile's data.
        self._visualization_update_timer.start()

        # Auto-enable focal move mode now that data is present
        if (
            hasattr(self, "_move_data_to_focus_cb")
            and not self._move_data_to_focus_cb.isChecked()
        ):
            self._move_data_to_focus_cb.setChecked(True)

        # Re-enable the populate button and fusion combo
        if hasattr(self, "populate_btn"):
            self.populate_btn.setEnabled(True)
            self.populate_btn.setToolTip(
                "Capture frames from Live View and accumulate into 3D volume"
            )
        if hasattr(self, "_fusion_combo"):
            self._fusion_combo.setEnabled(True)

    def _on_tile_zstack_frame(
        self, image: np.ndarray, position: dict, z_index: int, frame_num: int
    ):
        """Handle incoming Z-stack frame from tile workflow.

        Buffers downsampled frames on the GUI thread (~0.5ms per frame).
        When a new tile starts, the previous tile's complete buffer is
        submitted to the background TileProcessingWorker for processing.

        Args:
            image: Frame data (H, W) uint16 array
            position: Tile position dict with x, y, z_min, z_max, filename
            z_index: Z-plane index (0-based)
            frame_num: Global frame number
        """
        if not self._tile_workflow_active:
            return

        # Skip live frame buffering when using disk-based tile loading —
        # load_completed_tile() handles 3D volume building from saved .raw files
        if getattr(self, "_tile_local_path", None):
            return

        z_min = position["z_min"]
        z_max = position["z_max"]
        channels = position.get("channels", [0])
        num_channels = len(channels)
        tile_key = (position["x"], position["y"])

        is_new_tile = tile_key not in self._tile_buffers_submitted and (
            self._current_tile_buffer is None
            or self._current_tile_buffer.tile_key != tile_key
        )

        if is_new_tile:
            # Submit PREVIOUS tile's buffer to background worker
            if (
                self._current_tile_buffer is not None
                and self._current_tile_buffer.frame_count > 0
            ):
                self.logger.info(
                    f"Tile {self._current_tile_buffer.tile_key} complete: "
                    f"{self._current_tile_buffer.frame_count} frames buffered, "
                    f"submitting to worker"
                )
                self._tile_buffers_submitted[self._current_tile_buffer.tile_key] = True
                if hasattr(self, "_tile_worker") and self._tile_worker:
                    self._tile_worker.submit_tile(self._current_tile_buffer)

                # NOTE: Do NOT trigger visualization update here.
                # The display transform blocks the GUI thread for 3-13s,
                # during which the camera deque overflows and frames are
                # lost.  Visualization updates are deferred to
                # finish_tile_workflows() after all tiles are collected.

            # CRITICAL: Force position update at start of each new tile
            if self.movement_controller:
                try:
                    pos = self.movement_controller.get_position()
                    if pos:
                        self.logger.info(
                            f"New tile starting - forcing position update: "
                            f"X={pos.x:.3f}, Y={pos.y:.3f}, Z={pos.z:.3f}"
                        )
                        self._on_position_changed(pos.x, pos.y, pos.z, pos.r)
                except Exception as e:
                    self.logger.warning(
                        f"Could not force position update for new tile: {e}"
                    )

            # Set reference on first tile
            if not self._tile_reference_set and self.voxel_storage:
                ref_x = position["x"]
                ref_y = position["y"]
                z_mid = (z_min + z_max) / 2
                ref_z = z_mid
                ref_r = position.get("r", self.last_stage_position.get("r", 0))

                self._tile_reference_position = {
                    "x": ref_x,
                    "y": ref_y,
                    "z": ref_z,
                    "r": ref_r,
                }
                self._tile_reference_set = True
                self.voxel_storage.set_reference_position(self._tile_reference_position)
                self.logger.info(
                    f"Sample View: Tile reference set to "
                    f"X={ref_x:.3f}, Y={ref_y:.3f}, Z={ref_z:.3f}, R={ref_r:.1f}°"
                )

            # Update last_stage_position for display transform (once per tile)
            z_mid_tile = (z_min + z_max) / 2
            self.last_stage_position = {
                "x": position["x"],
                "y": position["y"],
                "z": z_mid_tile,
                "r": position.get("r", self.last_stage_position.get("r", 0)),
            }

            # Create new buffer for this tile
            num_planes = position.get("num_planes")
            self._current_tile_buffer = TileFrameBuffer(
                tile_key=tile_key,
                position=position,
                channels=channels,
                z_min=z_min,
                z_max=z_max,
                reference_position=self._tile_reference_position,
                planes_per_channel=num_planes,
            )
            self.logger.info(
                f"Sample View: New tile buffer for ({position['x']:.3f}, {position['y']:.3f}), "
                f"expected {num_planes} planes/channel x {num_channels} channels"
                f" = {num_planes * num_channels if num_planes else '?'} total"
            )

        # Record the ORIGINAL frame size so the worker can rescale the stored
        # (~100px) frames to their true physical footprint (else tiles render
        # ~20x too small — isolated dots instead of a connected mosaic).
        if self._current_tile_buffer.source_frame_shape is None:
            self._current_tile_buffer.source_frame_shape = tuple(image.shape[:2])

        # Downsample and buffer (~0.5ms)
        downsampled = self._downsample_for_storage(image)
        self._current_tile_buffer.append(downsampled, z_index)

        # Diagnostic: log frame signal stats for first 30 frames + periodic samples
        # to detect channel interleave pattern
        frame_count = self._current_tile_buffer.frame_count
        if frame_count <= 30 or frame_count % 100 == 0:
            img_max = int(image.max())
            img_mean = float(image.mean())
            ds_max = int(downsampled.max())
            self.logger.info(
                f"  FRAME {frame_count}: z_idx={z_index} frame_num={frame_num} "
                f"raw_max={img_max} raw_mean={img_mean:.1f} ds_max={ds_max} "
                f"tile={tile_key} channels={channels}"
            )

        # Update progress bar (approximate, every 5th frame)
        if frame_count % 5 == 0:
            estimated_total = self._estimate_frames_per_tile(position, num_channels)
            total_tiles = max(1, len(self._expected_tiles))
            tile_idx = len(self._tile_buffers_submitted) + 1
            tile_fraction = min(1.0, frame_count / max(1, estimated_total))
            overall_percent = min(
                100, int(((tile_idx - 1 + tile_fraction) / total_tiles) * 100)
            )
            status = f"Tile {tile_idx}/{total_tiles}: {frame_count} frames"
            # ETA is driven by the tile-collection dialog's per-image
            # estimator; pass None so we don't clobber its label.
            self.update_workflow_progress(status, overall_percent, None)

        # Kick channel availability timer (will fire after processing catches up)
        self._channel_availability_timer.start()

    def _estimate_frames_per_tile(self, position: dict, num_channels: int) -> int:
        """Estimate total frames per tile for progress display only.

        Uses the same physics formula as before, but ONLY for the progress bar.
        Actual channel splitting uses exact counts in the background worker.
        """
        z_range = position["z_max"] - position["z_min"]
        z_velocity = position.get("z_velocity", 0)
        camera_fps = getattr(self, "_tile_camera_fps", 40.0)

        if z_velocity > 0 and z_range > 0:
            sweep_duration = z_range / z_velocity
            single_sweep_frames = int(sweep_duration * camera_fps)
            return single_sweep_frames * num_channels
        return 500  # Rough fallback

    def _start_loading_pulse(self):
        """Start a pulsing orange animation on the Load Raw Data button."""
        self._pulse_on = False
        if not hasattr(self, "_pulse_timer"):
            self._pulse_timer = QTimer(self)
            self._pulse_timer.timeout.connect(self._toggle_loading_pulse)
        self._pulse_timer.start(600)  # Toggle every 600ms
        # Set initial orange style
        self.load_tiles_btn.setStyleSheet(
            "QPushButton { background-color: #FF8C00; color: white; "
            "font-weight: bold; }"
        )

    def _toggle_loading_pulse(self):
        """Toggle button between orange and dark orange for pulsing effect."""
        self._pulse_on = not self._pulse_on
        if self._pulse_on:
            self.load_tiles_btn.setStyleSheet(
                "QPushButton { background-color: #CC6600; color: white; "
                "font-weight: bold; }"
            )
        else:
            self.load_tiles_btn.setStyleSheet(
                "QPushButton { background-color: #FF8C00; color: white; "
                "font-weight: bold; }"
            )

    def _stop_loading_pulse(self):
        """Stop the pulsing animation and restore default button style."""
        if hasattr(self, "_pulse_timer"):
            self._pulse_timer.stop()
        self.load_tiles_btn.setStyleSheet("")

    def _start_tile_worker(self):
        """Create and start the background tile processing thread."""
        from PyQt5.QtCore import QThread

        if not self.voxel_storage:
            self.logger.warning("Cannot start tile worker: no voxel_storage")
            return

        self._tile_worker_thread = QThread()
        fusion_mode = "maximum"
        if hasattr(self, "_fusion_combo"):
            fusion_mode = self._fusion_combo.currentText().lower()
        self._tile_worker = TileProcessingWorker(
            voxel_storage=self.voxel_storage,
            config=self._config,
            invert_x=self._invert_x,
            update_mode=fusion_mode,
        )
        self._tile_worker.moveToThread(self._tile_worker_thread)

        # Connect signals
        self._tile_worker_thread.started.connect(self._tile_worker.run)
        self._tile_worker.tile_processed.connect(self._on_tile_processed)
        self._tile_worker.error.connect(
            lambda msg: self.logger.error(f"Tile worker error: {msg}")
        )

        self._tile_worker_thread.start()
        self.logger.info("Tile processing worker thread started")

    def _stop_tile_worker(self):
        """Shut down the background tile processing thread.

        Waits for the worker to finish its current tile before destroying
        the thread. The worker checks _shutdown between tiles, so the worst
        case wait is one tile processing time (~3-15s).
        """
        if hasattr(self, "_tile_worker") and self._tile_worker:
            self._tile_worker.shutdown()
        if hasattr(self, "_tile_worker_thread") and self._tile_worker_thread:
            self._tile_worker_thread.quit()
            if not self._tile_worker_thread.wait(60000):
                self.logger.warning(
                    "Tile worker thread did not stop within 60s, terminating"
                )
                self._tile_worker_thread.terminate()
                self._tile_worker_thread.wait(5000)
            self.logger.info("Tile processing worker thread stopped")
        self._tile_worker = None
        self._tile_worker_thread = None

    def _on_tile_processed(self, tile_key, stats):
        """Handle tile processing completion from background worker.

        Called on the GUI thread via Qt signal.
        """
        self.logger.info(f"Tile {tile_key} processed: {stats}")

        # Kick channel availability timer (lightweight: just enables checkboxes)
        if hasattr(self, "_channel_availability_timer"):
            self._channel_availability_timer.start()

        # Track progress during disk loading
        if getattr(self, "_disk_load_active", False):
            self._disk_tiles_processed = getattr(self, "_disk_tiles_processed", 0) + 1
            total = getattr(self, "_disk_tiles_total", 0)
            processed = self._disk_tiles_processed
            if total > 0:
                self.load_tiles_btn.setText(f"Processing {processed}/{total}...")
            # Check if all tiles are processed and reading is done
            if getattr(self, "_disk_reading_done", False) and processed >= total:
                self._finalize_disk_load()
                return

        # Only kick visualization if neither tile workflow NOR disk loading is active.
        # During tile acquisition, display transforms block the GUI thread
        # for 3-34s (growing with accumulated data), causing the camera deque
        # to overflow and lose frames.  During disk loading, per-tile transforms
        # cause ~4 min lock contention per tile.  Both paths call
        # _update_visualization() once at the end.
        if not getattr(self, "_tile_workflow_active", False) and not getattr(
            self, "_disk_load_active", False
        ):
            if hasattr(self, "_visualization_update_timer"):
                self._visualization_update_timer.start()

        # Auto-enable focal move mode now that data is present
        if (
            hasattr(self, "_move_data_to_focus_cb")
            and not self._move_data_to_focus_cb.isChecked()
        ):
            self._move_data_to_focus_cb.setChecked(True)

    # ── Disk tile loading ──────────────────────────────────────────────

    def _on_load_tiles_from_disk_clicked(self):
        """Browse to a date folder and load raw tile data through the tile worker."""
        from PyQt5.QtWidgets import QFileDialog, QMessageBox

        if not self.voxel_storage:
            QMessageBox.warning(
                self, "No Storage", "Voxel storage not initialized. Open 3D view first."
            )
            return

        # Start from last MIP browse path, or fall back to mapped data drive
        default_path = ""
        if self._configuration_service:
            saved = self._configuration_service.get_mip_browse_path()
            if saved and Path(saved).exists():
                default_path = saved
            else:
                # Fall back to first mapped local drive (e.g. G:/CTLSM1)
                for (
                    local_path
                ) in self._configuration_service.get_drive_mappings().values():
                    if Path(local_path).exists():
                        default_path = local_path
                        break

        date_dir = QFileDialog.getExistingDirectory(
            self,
            "Select Date Folder with Tile Data",
            default_path,
            QFileDialog.ShowDirsOnly,
        )
        if not date_dir:
            return

        # Remember for next time
        if self._configuration_service:
            self._configuration_service.set_mip_browse_path(date_dir)

        self.logger.info(f"Loading tiles from disk: {date_dir}")

        # Suppress per-tile visualization updates during bulk load
        self._disk_load_active = True
        # Block stage-driven transforms until first viz update completes
        self._viz_initial_pending = True

        # Clear existing data
        self.clear_data_for_workflows()

        # Start tile processing worker (same as live path)
        self._start_tile_worker()

        # Create loader on a background thread
        from PyQt5.QtCore import QThread

        from py2flamingo.visualization.disk_tile_loader import DiskTileLoader

        self._disk_loader_thread = QThread()
        self._disk_loader = DiskTileLoader(
            date_dir=date_dir,
            tile_worker=self._tile_worker,
            voxel_storage=self.voxel_storage,
            invert_x=self._invert_x,
            reference_rotation=self.last_stage_position.get("r", 0.0),
        )
        self._disk_loader.moveToThread(self._disk_loader_thread)

        # Connect signals
        self._disk_loader_thread.started.connect(self._disk_loader.run)
        self._disk_loader.progress.connect(self._on_disk_load_progress)
        self._disk_loader.finished.connect(self._on_disk_load_finished)
        self._disk_loader.error.connect(
            lambda msg: self.logger.warning(f"Disk loader: {msg}")
        )

        # Track tile counts for two-phase progress
        self._disk_tiles_submitted = 0
        self._disk_tiles_total = 0
        self._disk_tiles_processed = 0
        self._disk_reading_done = False

        # Start pulsing animation on the button
        self._start_loading_pulse()

        self.load_tiles_btn.setEnabled(False)
        self.load_tiles_btn.setText("Reading tiles...")
        if hasattr(self, "_fusion_combo"):
            self._fusion_combo.setEnabled(False)
        self._disk_loader_thread.start()

    def _on_disk_load_progress(self, current, total, description):
        """Update UI with disk loading progress."""
        self.logger.info(description)
        self._disk_tiles_submitted = current
        self._disk_tiles_total = total
        self.load_tiles_btn.setText(f"Reading {current}/{total} tiles...")

    def _on_disk_load_finished(self, success, message):
        """Handle disk tile READING completion.

        The DiskTileLoader has finished reading and submitting tiles,
        but the TileProcessingWorker may still be processing them.
        Switch to phase 2 (processing) and wait for the worker to finish.
        """
        self.logger.info(f"Disk read finished: success={success}, {message}")
        self._disk_read_success = success
        self._disk_read_message = message
        self._disk_reading_done = True

        # Clean up loader thread (reading is done)
        if hasattr(self, "_disk_loader_thread") and self._disk_loader_thread:
            self._disk_loader_thread.quit()
            self._disk_loader_thread.wait(5000)
            self._disk_loader_thread = None
            self._disk_loader = None

        # Check if worker is already done (small datasets)
        if self._disk_tiles_processed >= self._disk_tiles_total:
            self._finalize_disk_load()
        else:
            # Update button to show processing phase
            remaining = self._disk_tiles_total - self._disk_tiles_processed
            self.load_tiles_btn.setText(
                f"Processing {self._disk_tiles_processed}/{self._disk_tiles_total}..."
            )
            self.logger.info(
                f"Waiting for tile worker to process {remaining} remaining tiles"
            )

    def _finalize_disk_load(self):
        """Final cleanup after all tiles are read AND processed."""
        from PyQt5.QtWidgets import QMessageBox

        self.logger.info("All tiles processed, finalizing disk load")

        self._disk_load_active = False
        self._stop_loading_pulse()

        # Stop tile worker
        self._stop_tile_worker()

        # Sync stage position with the data's reference position so that
        # the display transform produces zero delta and data appears centered.
        if self.voxel_storage and self.voxel_storage.reference_stage_position:
            ref = self.voxel_storage.reference_stage_position
            self.last_stage_position = dict(ref)
            self.logger.info(
                f"Synced stage position to data reference: "
                f"X={ref['x']:.3f}, Y={ref['y']:.3f}, Z={ref['z']:.3f}, "
                f"R={ref.get('r', 0.0):.1f}°"
            )

        # Enable channel controls for channels that now have data
        self._update_channel_availability()

        # Update visualization
        self._update_visualization()

        # Auto-enable focal move mode
        if hasattr(self, "_move_data_to_focus_cb"):
            self._move_data_to_focus_cb.setChecked(True)

        # Restore button and fusion combo
        self.load_tiles_btn.setText("Load Raw Data")
        self.load_tiles_btn.setEnabled(True)
        if hasattr(self, "_fusion_combo"):
            self._fusion_combo.setEnabled(True)

        success = getattr(self, "_disk_read_success", True)
        message = getattr(self, "_disk_read_message", "Load complete")
        if success:
            QMessageBox.information(self, "Load Complete", message)
        else:
            QMessageBox.warning(self, "Load Issue", message)
