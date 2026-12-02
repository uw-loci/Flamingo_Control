"""
Camera subsystem service for Flamingo microscope.

Handles all camera-related commands including image size queries,
field of view, snapshots, and live view control with live data streaming.
"""

import socket
import struct
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import numpy as np

from py2flamingo.core import server_layout
from py2flamingo.core.command_codes import FIXED
from py2flamingo.services.microscope_command_service import MicroscopeCommandService

# Bytes before each frame's pixels on the live-view socket: the server's
# ``struct ImageHeader`` (Shared/IncludesCamera/CameraInc.h), 12 x 32-bit,
# written whole by TCPIPServerDataRelay::sendDataToClients. The same in 3.0.0.
LIVE_HEADER_SIZE = 48
_LIVE_HEADER_FORMAT = "<8I4i"


@dataclass
class ImageHeader:
    """The header the server sends before each live-view frame (48 bytes).

    Until 2026-11-19 this read 10 fields (40 bytes) and named fields 5-7
    timestamp, frame number and exposure; the server has none of those. The
    two words it did not read began every frame's pixel data, so each image
    was shifted by 4 pixels and the framing had to be recovered on every frame
    (the "8 bytes short per frame" of 2026-08-27, ``_resync_to_header``).
    """

    image_size: int  # Total size of image data in bytes
    image_width: int  # Width in pixels
    image_height: int  # Height in pixels
    image_scale_min: int  # Display scaling minimum
    image_scale_max: int  # Display scaling maximum
    device_index: int = 0  # Which camera
    options_settings1: int = 0  # Display options (zoom, crosshair, overlay)
    options_settings2: int = 0  # Crosshair position
    image_index_start: int = 0  # Workflow: first plane saved
    image_index_stop: int = 0  # Workflow: last plane saved
    image_index: int = 0  # Index of this image (counts up in a stack)
    image_total: int = 0  # Images in the stack

    @property
    def frame_number(self) -> int:
        """The server's image index; it has no separate frame counter."""
        return self.image_index

    @property
    def timestamp_ms(self) -> int:
        """Always 0: the server's header carries no timestamp."""
        return 0

    # Largest sensor dimension we will believe. The PCO Edge is 2048; this
    # leaves generous room for a bigger camera without accepting the
    # multi-million-pixel dimensions that a misaligned read produces.
    MAX_DIM = 8192

    def is_plausible(self) -> bool:
        """Could this have been written by the server, or is it misread bytes?

        The size field is the check that matters: `image_size` must be exactly
        the two-bytes-per-pixel payload the dimensions imply. Image data
        interpreted as a header passes none of these, because three unrelated
        words almost never satisfy that identity.

        Deliberately shape-agnostic -- 1024x2048 and 2048x1024 are as valid as
        a square AOI.
        """
        return (
            8 <= self.image_width <= self.MAX_DIM
            and 8 <= self.image_height <= self.MAX_DIM
            and self.image_size == self.image_width * self.image_height * 2
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> "ImageHeader":
        """Parse the 48-byte header.

        Raises:
            ValueError: If data is not LIVE_HEADER_SIZE bytes
        """
        if len(data) != LIVE_HEADER_SIZE:
            raise ValueError(
                f"Header must be {LIVE_HEADER_SIZE} bytes, got {len(data)}"
            )
        return cls(*struct.unpack(_LIVE_HEADER_FORMAT, data))


class CameraCommandCode:
    """Camera subsystem command codes from CommandCodes.h (0x3000 range)."""

    # Query commands
    IMAGE_SIZE_GET = FIXED["CAMERA_IMAGE_SIZE_GET"]  # 0x3027
    PIXEL_FIELD_OF_VIEW_GET = FIXED["CAMERA_PIXEL_FIELD_OF_VIEW_GET"]  # 0x3037
    EXPOSURE_GET = FIXED[
        "CAMERA_EXPOSURE_GET"
    ]  # 0x300A - exposure time, int32Data0 in MILLISECONDS

    # The only way to confirm a light-sheet line time actually took effect.
    #
    # None of the four LIGHT_SHEET_MODE_* commands has a GET counterpart in the
    # 3.0.0 server header -- they are write-only, so the camera will never say
    # what slit geometry it is running. Readout time is the back door: a rolling
    # shutter reads one row per line time, so `readout / rows` IS the line time,
    # and the line time is the setting that matters most because it alone sets
    # the frame rate and therefore the stage speed.
    READ_OUT_TIME_GET = FIXED[
        "CAMERA_READ_OUT_TIME_GET"
    ]  # 0x302C - returns readout time (microseconds)

    # The camera's own idea of its frame rate. In an external trigger mode this
    # is its FREE-RUNNING period, not what it is delivering -- it has no way to
    # know the master clock. Worth reading precisely so it can be compared
    # against measured delivery rather than trusted.
    FPS_GET = FIXED["CAMERA_FPS_GET"]  # 0x3018

    # Action commands
    SNAPSHOT = FIXED["CAMERA_SNAPSHOT_GET"]  # 0x3006 - take single image
    LIVE_VIEW_START = FIXED[
        "CAMERA_LIVE_VIEW_START"
    ]  # 0x3007 - start continuous imaging
    LIVE_VIEW_STOP = FIXED["CAMERA_LIVE_VIEW_STOP"]  # 0x3008 - stop continuous imaging
    WORKFLOW_START = FIXED["CAMERA_WORK_FLOW_START"]  # 0x3004
    WORKFLOW_STOP = FIXED["CAMERA_WORK_FLOW_STOP"]  # 0x3005

    # Camera ROI / AOI (hardware crop on the PCO sensor). Codes per
    # oldcodereference/CommandCodes_Reference.txt (IMAGE_SIZE_GET=12327,
    # PIXEL_FIELD=12343).
    # This firmware exposes only LEFT and TOP edges: the PCO Edge enforces a
    # SYMMETRIC ROI, so setting the left inset mirrors the right edge and the top
    # inset mirrors the bottom — together they define a CENTERED square. The
    # edge value (1-indexed pixel) is carried in int32Data0 (params[3]).
    # --- ASLM light-sheet (swept-waist) control ---
    #
    # Verified against the ScopeControl 3.0.0 source, 2026-09-19
    # (Linux/ControlSystem/Subsystems/Camera/PCOBase.cpp). Every one of these
    # reads **int32Data0** and nothing else, and each maps onto one PCO SDK
    # call, so the semantics are the SDK's rather than ours:
    #
    #   LIGHT_SHEET_MODE_ON_OFF        -> PCO_SetCmosLineTiming wParameter
    #   LIGHT_SHEET_MODE_EXPOSURE_TIME -> PCO_SetCmosLineTiming dwLineTime
    #   LIGHT_SHEET_MODE_LINES         -> PCO_SetCmosLineExposureDelay dwExposureLines
    #   LIGHT_SHEET_MODE_DELAY_LINES   -> PCO_SetCmosLineExposureDelay dwDelayLines
    #
    # Naming trap worth stating once: the field the vendor GUI labels
    # "Exposure Time (ns)" is the **line time**, not the exposure. The exposure
    # is lines x line_time, which the GUI shows separately. Sending a real
    # exposure here would set an absurd line time.
    LIGHT_SHEET_MODE_ON_OFF = FIXED[
        "CAMERA_LIGHT_SHEET_MODE_ON_OFF"
    ]  # 0x3030 - int32Data0: 1 = on, anything else = off
    LIGHT_SHEET_MODE_LINES = FIXED[
        "CAMERA_LIGHT_SHEET_MODE_LINES"
    ]  # 0x3031 - slit width in sensor rows
    LIGHT_SHEET_MODE_DELAY_LINES = FIXED[
        "CAMERA_LIGHT_SHEET_MODE_DELAY_LINES"
    ]  # 0x3032 - delay lines (0 in normal use)
    LIGHT_SHEET_MODE_EXPOSURE_TIME = FIXED[
        "CAMERA_LIGHT_SHEET_MODE_EXPOSURE_TIME"
    ]  # 0x3033 - LINE time, in the camera's timebase

    # Settable. 0x0002 is "external exposure start & software trigger", which
    # the vendor GUI calls "Ext-Exp. Start" -- the mode real ASLM experiments run in.
    TRIGGER_MODE_SET = FIXED["CAMERA_TRIGGER_MODE_SET"]  # 0x300D
    TRIGGER_MODE_GET = FIXED["CAMERA_TRIGGER_MODE_GET"]  # 0x300E

    # READ-ONLY over the socket, despite the names. PCOBase::ShutterModeSet and
    # ::ReadoutFormatSet both just call their Get counterpart and report the
    # camera's current state -- they set nothing. "Rolling Shutter" and
    # "Single Top Down" have to be selected in the vendor software; this client
    # can only read them back and say whether they are right.
    SHUTTER_MODE_GET = FIXED["CAMERA_SHUTTER_MODE"]  # 0x302E
    READOUT_FORMAT_GET = FIXED["CAMERA_READOUT_FORMAT"]  # 0x302F

    ROI_LEFT_SET = FIXED["CAMERA_ROI_LEFT_SET"]  # 0x300F
    ROI_LEFT_GET = FIXED["CAMERA_ROI_LEFT_GET"]  # 0x3010
    ROI_TOP_SET = FIXED["CAMERA_ROI_TOP_SET"]  # 0x3011
    ROI_TOP_GET = FIXED["CAMERA_ROI_TOP_GET"]  # 0x3012


class CameraService(MicroscopeCommandService):
    """
    Service for camera operations on Flamingo microscope.

    Provides high-level methods for camera control that handle
    command encoding, socket communication, and response parsing.
    Also manages live data streaming from the image data port (53718).

    Example:
        >>> camera = CameraService(connection)
        >>> width, height = camera.get_image_size()
        >>> print(f"Camera resolution: {width}x{height}")
        Camera resolution: 2048x2048
        >>>
        >>> # Start live view with callback
        >>> def on_image(image, header):
        ...     print(f"Received {header.image_width}x{header.image_height} image")
        >>> camera.set_image_callback(on_image)
        >>> camera.start_live_view_streaming()
        >>> # Images will be delivered to callback
        >>> camera.stop_live_view_streaming()
    """

    def __init__(self, connection):
        """
        Initialize camera service with live streaming support.

        Args:
            connection: MVCConnectionService instance
        """
        super().__init__(connection)

        # Live data streaming
        self._data_socket: Optional[socket.socket] = None
        self._data_thread: Optional[threading.Thread] = None
        self._streaming = False
        self._streaming_lock = threading.Lock()

        # Bytes read past a header during a resync, served back before the
        # socket on the next read. Reset with each stream so a recovery from one
        # session cannot leak into the next.
        self._rx_pushback = bytearray()

        # Image callback
        self._image_callback: Optional[Callable] = None

        # Frame rate calculation
        self._last_frame_time: float = 0
        self._frame_times: list = []
        self._max_frame_history = 30

        # Fast frame buffer (thread-safe queue)
        # Camera sends frames fast -> buffer them ALL
        # Downstream processing pulls and drops as needed
        self._frame_buffer_lock = threading.Lock()
        self._frame_buffer = deque(maxlen=20)  # Keep last 20 frames max
        self._dropped_frame_count = 0

        # Cached image size from live streaming (when camera query returns 0x0)
        self._cached_image_size: Optional[Tuple[int, int]] = None
        # Camera binning (horizontal, vertical); None until read from the camera.
        self._binning: Optional[Tuple[int, int]] = None

    def _note_image_size(self, width: int, height: int) -> None:
        """Cache the active image size and publish it to the hardware config.

        The camera AOI can change (Mac C++ side or our Live AOI control); FOV
        sizing for tiling/scan-area/jogs must track it. Best-effort: never
        raises from this path (it runs in the live-stream loop).
        """
        self._cached_image_size = (width, height)
        try:
            from py2flamingo.configs.config_loader import set_camera_aoi

            # The config keeps the AOI in sensor pixels; the image is binned.
            bx, by = getattr(self, "_binning", None) or (1, 1)
            set_camera_aoi(width * bx, height * by)
        except Exception:
            self.logger.debug("could not publish camera AOI to config", exc_info=True)

    def get_image_size(self) -> Tuple[int, int]:
        """
        Get camera image dimensions in pixels.

        First queries the camera directly. If the camera returns 0x0
        (which can happen when not streaming), uses cached size from
        previous live streaming session if available.

        Returns:
            Tuple of (width, height) in pixels, e.g., (2048, 2048)

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> width, height = camera_service.get_image_size()
            >>> print(f"Setting up buffer for {width}x{height} image")
        """
        self.logger.info("Getting camera image size...")

        if getattr(self, "_binning", None) is None:
            # The size is published to the config in sensor pixels, which needs
            # the binning; read it once (set_binning keeps it current).
            self.get_binning()

        result = self._query_command(
            CameraCommandCode.IMAGE_SIZE_GET, "CAMERA_IMAGE_SIZE_GET"
        )

        if not result["success"]:
            raise RuntimeError(
                f"Failed to get image size: {result.get('error', 'Unknown error')}"
            )

        params = result["parsed"]["params"]
        width = params[3]  # X dimension in Param[3]
        height = params[4]  # Y dimension in Param[4]

        # If camera returns 0x0, try cached value from live streaming
        if width == 0 or height == 0:
            if self._cached_image_size:
                width, height = self._cached_image_size
                self.logger.info(
                    f"Camera returned 0x0, using cached size: {width}x{height} pixels"
                )
            else:
                self.logger.warning("Camera returned 0x0 and no cached size available")
        else:
            # Update cache with fresh value
            self._note_image_size(width, height)

        self.logger.info(f"Camera image size: {width}x{height} pixels")
        return (width, height)

    def get_pixel_field_of_view(self) -> float:
        """
        Get pixel field of view (physical size per pixel).

        Returns:
            Pixel size in millimeters per pixel

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> pixel_size_mm = camera_service.get_pixel_field_of_view()
            >>> print(f"Each pixel = {pixel_size_mm * 1000:.3f} micrometers")
            Each pixel = 0.253 micrometers
        """
        self.logger.info("Getting pixel field of view...")

        result = self._query_command(
            CameraCommandCode.PIXEL_FIELD_OF_VIEW_GET, "CAMERA_PIXEL_FIELD_OF_VIEW_GET"
        )

        if not result["success"]:
            raise RuntimeError(
                f"Failed to get pixel FOV: {result.get('error', 'Unknown error')}"
            )

        # Pixel FOV returned in Value field (double)
        pixel_size_mm = result["parsed"]["value"]

        self.logger.info(
            f"Pixel field of view: {pixel_size_mm} mm/pixel ({pixel_size_mm * 1000:.3f} µm/pixel)"
        )
        return pixel_size_mm

    # ------------------------------------------------------------------ #
    # Binning (server builds from 2026-11-13)
    # ------------------------------------------------------------------ #

    #: Binning values offered. The camera can report linear stepping, but a
    #: value that does not divide the sensor evenly (3 on 2048 pixels) does not
    #: arm, so the server's own client offers powers of two only.
    BINNING_CHOICES: Tuple[int, ...] = (1, 2, 4)

    @staticmethod
    def binning_available() -> bool:
        """Does the connected server build have the binning commands?"""
        layout = server_layout.active()
        return layout is not None and "CAMERA_BINNING_SET" in layout.codes

    def _note_binning(self, horizontal: int, vertical: int) -> None:
        self._binning = (horizontal, vertical)
        try:
            from py2flamingo.configs.config_loader import set_camera_binning

            set_camera_binning(horizontal, vertical)
        except Exception:
            self.logger.debug("could not publish binning to config", exc_info=True)

    def get_binning(self) -> Tuple[int, int]:
        """Camera binning as (horizontal, vertical); (1, 1) is none.

        BINNING_GET answers with horizontal in int32Data0 and vertical in
        int32Data1. A server build without the command, or a failed read, is
        reported as the last known value, (1, 1) if there is none.
        """
        # getattr: some tests build the service without __init__.
        last = getattr(self, "_binning", None) or (1, 1)
        if not self.binning_available():
            self._note_binning(*last)
            return last
        result = self._query_command(
            server_layout.code("CAMERA_BINNING_GET"), "CAMERA_BINNING_GET"
        )
        if not result.get("success"):
            self.logger.warning(
                f"Could not read camera binning ({result.get('error')}); "
                f"assuming {last[0]}x{last[1]}"
            )
            self._note_binning(*last)
            return last
        params = result["parsed"]["params"]
        horizontal, vertical = int(params[3]), int(params[4])
        if horizontal <= 0 or vertical <= 0:
            self.logger.warning(
                f"Camera reported binning {horizontal}x{vertical}; "
                f"assuming {last[0]}x{last[1]}"
            )
            self._note_binning(*last)
            return last
        self._note_binning(horizontal, vertical)
        return (horizontal, vertical)

    def set_binning(
        self, horizontal: int, vertical: Optional[int] = None
    ) -> Dict[str, Any]:
        """Set the camera binning; ``vertical`` defaults to ``horizontal``.

        The server stops the camera's recording state for this, so stop live
        view first, and it only takes the command while idle. On success the
        camera's ROI is the FULL FRAME at the new binning: any crop is gone and
        has to be set again. A value the camera cannot arm with is reverted by
        the server, which keeps its previous binning (status 2).

        Returns ``success`` (the command was answered), ``applied`` (the camera
        now has the binning asked for), ``reverted``, ``binning`` (what the
        camera reports afterwards) and the image ``width``/``height`` in image
        pixels. ``error`` when not successful.
        """
        vertical = horizontal if vertical is None else vertical
        horizontal, vertical = int(horizontal), int(vertical)
        if not self.binning_available():
            return {
                "success": False,
                "error": "This server build has no camera binning (added 2026-11-13).",
            }
        if (
            horizontal not in self.BINNING_CHOICES
            or vertical not in self.BINNING_CHOICES
        ):
            return {
                "success": False,
                "error": f"Binning {horizontal}x{vertical} is not one of "
                f"{', '.join(f'{b}x{b}' for b in self.BINNING_CHOICES)}",
            }
        self.logger.info(f"Setting camera binning to {horizontal}x{vertical}")
        code = server_layout.code("CAMERA_BINNING_SET")
        # The server re-arms the camera before it answers, and again if it has
        # to revert, so allow longer than a plain setting.
        result = self._send_command(
            command_code=code,
            command_name="CAMERA_BINNING_SET",
            params=[0, 0, 0, horizontal, vertical, 0, 0],
            timeout=15.0,
        )
        if not result.get("success"):
            return {
                "success": False,
                "error": f"BINNING_SET failed: {result.get('error')}",
            }
        status = int((result.get("parsed") or {}).get("status_code", 1))
        # The reply to SET holds the values asked for; GET holds the camera's.
        binning = self.get_binning()
        try:
            width, height = self.get_image_size()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(f"Image size not read after binning change: {exc}")
            width = height = None
        applied = binning == (horizontal, vertical)
        if status == 0:
            return {
                "success": False,
                "error": "the camera could not be armed after the binning change",
                "binning": binning,
            }
        if not applied:
            self.logger.warning(
                f"Binning {horizontal}x{vertical} not taken; the camera has "
                f"{binning[0]}x{binning[1]} (status {status})"
            )
        return {
            "success": True,
            "applied": applied,
            "reverted": status == 2,
            "binning": binning,
            "width": width,
            "height": height,
        }

    @staticmethod
    def _centered_roi_edges(sensor_px: int, side_px: int) -> Tuple[int, int]:
        """1-indexed first and last pixel of a centered ``side_px`` span.

        ``(inset + 1, inset + side_px)`` with ``inset = (sensor_px - side_px) // 2``,
        so the full frame is ``(1, sensor_px)``. The server reads both:
        ROI_LEFT_SET takes the left edge in int32Data0 and the RIGHT edge in
        int32Data1 (ROI_TOP_SET: top and bottom), in 3.0.0 and later
        (PCOBase::ROIset). Sending only the first edge asked for a right edge
        of 0, which the 2026-11-13 build reverts (status 2).
        """
        inset = (sensor_px - side_px) // 2
        return inset + 1, inset + side_px

    def set_centered_aoi(
        self,
        width_px: int,
        height_px: int,
        sensor_w: int = 2048,
        sensor_h: int = 2048,
    ) -> Dict[str, Any]:
        """Set a CENTERED camera ROI (live AOI) of ``width_px`` × ``height_px``.

        Sizes are in SENSOR pixels whatever the binning: 2048 x 2048 is the
        full frame at 1x1 and at 2x2 (where the image is 1024 x 1024).

        ROI_LEFT_SET sets the left and right edges, ROI_TOP_SET the top and
        bottom, each centered on the sensor, so width and height are
        independent and need not be equal.
        Re-reads the resulting image size to confirm.

        IMPORTANT: the firmware drops the camera's recording state to change the
        ROI, so callers should stop live view before calling and restart it
        afterwards.

        Returns a dict: ``success``, ``requested_width``/``requested_height``,
        the actual ``width``/``height`` reported after the change, and
        ``applied`` (whether the read-back matches the request).
        """
        if width_px <= 0 or width_px > sensor_w:
            return {
                "success": False,
                "error": f"AOI width {width_px} out of range (1..{sensor_w})",
            }
        if height_px <= 0 or height_px > sensor_h:
            return {
                "success": False,
                "error": f"AOI height {height_px} out of range (1..{sensor_h})",
            }

        # The camera takes its ROI in binned pixels; the AOI here is in sensor
        # pixels. Read the binning rather than trust a cached one: it can be
        # changed from the server's own client.
        bx, by = self.get_binning()
        if width_px % bx or height_px % by:
            return {
                "success": False,
                "error": f"AOI {width_px}x{height_px} is not a whole number of "
                f"{bx}x{by} binned pixels",
            }
        left, right = self._centered_roi_edges(sensor_w // bx, width_px // bx)
        top, bottom = self._centered_roi_edges(sensor_h // by, height_px // by)
        self.logger.info(
            f"Setting centered AOI {width_px}x{height_px} on a "
            f"{sensor_w}x{sensor_h}px sensor at {bx}x{by} binning "
            f"(ROI x {left}-{right}, y {top}-{bottom})"
        )

        def _send_edge(code: int, name: str, first: int, last: int) -> Dict[str, Any]:
            # PCOBase::ROIset reads int32Data0 (params[3]) as the left/top edge
            # and int32Data1 (params[4]) as the right/bottom edge.
            return self._send_command(
                command_code=code,
                command_name=name,
                params=[0, 0, 0, int(first), int(last), 0, 0],
                value=0.0,
            )

        left_res = _send_edge(
            CameraCommandCode.ROI_LEFT_SET, "CAMERA_ROI_LEFT_SET", left, right
        )
        if not left_res.get("success"):
            return {
                "success": False,
                "error": f"ROI_LEFT_SET failed: {left_res.get('error')}",
            }
        top_res = _send_edge(
            CameraCommandCode.ROI_TOP_SET, "CAMERA_ROI_TOP_SET", top, bottom
        )
        if not top_res.get("success"):
            return {
                "success": False,
                "error": f"ROI_TOP_SET failed: {top_res.get('error')}",
            }

        # Confirm the camera actually applied the crop. The image size comes
        # back in binned pixels; report it in sensor pixels like the request.
        try:
            image_w, image_h = self.get_image_size()
            width, height = image_w * bx, image_h * by
        except Exception as exc:  # noqa: BLE001
            return {
                "success": True,
                "requested_width": width_px,
                "requested_height": height_px,
                "width": None,
                "height": None,
                "applied": False,
                "warning": f"ROI commands sent but could not read back size: {exc}",
            }

        applied = width == width_px and height == height_px
        if not applied:
            self.logger.warning(
                f"AOI read-back {width}x{height} does not match requested "
                f"{width_px}x{height_px} — the firmware may use different ROI "
                f"semantics"
            )
        return {
            "success": True,
            "requested_width": width_px,
            "requested_height": height_px,
            "width": width,
            "height": height,
            "applied": applied,
        }

    def set_centered_square_aoi(
        self, side_px: int, sensor_px: int = 2048
    ) -> Dict[str, Any]:
        """Set a CENTERED SQUARE camera ROI of ``side_px`` pixels.

        Thin wrapper over :meth:`set_centered_aoi` for callers that only offer a
        single square size. Returns the same dict plus ``requested_side`` for
        backward compatibility.
        """
        result = self.set_centered_aoi(
            side_px, side_px, sensor_w=sensor_px, sensor_h=sensor_px
        )
        result.setdefault("requested_side", side_px)
        return result

    def get_exposure(self) -> float:
        """
        Get current camera exposure time in microseconds.

        Queries the camera via CAMERA_EXPOSURE_GET (0x300A) command.

        Returns:
            Exposure time in microseconds

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> exposure_us = camera_service.get_exposure()
            >>> print(f"Exposure: {exposure_us} us ({exposure_us/1000:.2f} ms)")
            Exposure: 25000.0 us (25.00 ms)
        """
        self.logger.info("Getting camera exposure time...")

        result = self._query_command(
            CameraCommandCode.EXPOSURE_GET, "CAMERA_EXPOSURE_GET"
        )

        if not result["success"]:
            raise RuntimeError(
                f"Failed to get exposure: {result.get('error', 'Unknown error')}"
            )

        parsed = result["parsed"]

        # The server answers in whole MILLISECONDS: PCOBase::getExposureTime
        # puts GetTimeValueMS(exposure, timebase) in int32Data0 (3.0.0 and
        # later). This read it as microseconds, so 25 ms came back as 25 us;
        # once workflows carried the exposure to the server (2026-11-21) a
        # workflow built from the detected settings asked for 1 ms.
        params = parsed["params"]
        exposure_ms = float(params[3]) if len(params) > 3 else 0.0
        exposure_us = exposure_ms * 1000.0

        self.logger.info(
            f"Camera exposure: {exposure_us} us ({exposure_us/1000:.2f} ms)"
        )
        return exposure_us

    # ------------------------------------------------------------------ #
    # ASLM light-sheet (swept-waist) control
    # ------------------------------------------------------------------ #

    def set_light_sheet_mode(self, enabled: bool) -> dict:
        """Turn the camera's rolling-slit light-sheet mode on or off.

        With it off the whole AOI integrates together and sweeping the sheet
        cannot sharpen anything, however the waist is driven.
        """
        return self._send_command(
            CameraCommandCode.LIGHT_SHEET_MODE_ON_OFF,
            "CAMERA_LIGHT_SHEET_MODE_ON_OFF",
            params=[0, 0, 0, 1 if enabled else 0, 0, 0, 0],
            value=0.0,
        )

    def set_light_sheet_line_time(self, line_time_ns: int) -> dict:
        """Set the per-row line time -- the pace the slit sweeps the sensor.

        This is the field the vendor GUI labels "Exposure Time (ns)", which it
        is not: the exposure is ``lines x line_time``. It is the single number
        that sets the frame rate, because a frame is
        ``rows x line_time`` -- 2048 rows at 44364 ns gives 90.86 ms, i.e. the
        11.00 fps a real ASLM run on this scope reports.

        Sent in the camera's CURRENT timebase, which this command does not
        change: `PCOBase::LightSheetModeExposureTimeSet` reads the timebase
        back and reuses it. Nanoseconds on the rigs seen so far, but a camera
        left in microseconds would read 44364 as 44 ms.
        """
        return self._send_command(
            CameraCommandCode.LIGHT_SHEET_MODE_EXPOSURE_TIME,
            "CAMERA_LIGHT_SHEET_MODE_EXPOSURE_TIME",
            params=[0, 0, 0, int(line_time_ns), 0, 0, 0],
            value=0.0,
        )

    def set_light_sheet_exposure_lines(self, lines: int) -> dict:
        """Set the slit width, in sensor rows.

        The sectioning/signal trade-off in one number: the slit is ``rows /
        lines`` times thinner than the full frame and collects exactly that
        fraction of the light. It does NOT change the frame rate -- the line
        time does.
        """
        return self._send_command(
            CameraCommandCode.LIGHT_SHEET_MODE_LINES,
            "CAMERA_LIGHT_SHEET_MODE_LINES",
            params=[0, 0, 0, int(lines), 0, 0, 0],
            value=0.0,
        )

    def set_light_sheet_delay_lines(self, delay_lines: int = 0) -> dict:
        """Offset the slit from the sweep, in rows. 0 in normal use.

        Non-zero shifts which part of the sample the open slit is looking at
        relative to where the waist is, so it is the knob for correcting a
        sheet that leads or lags the readout.
        """
        return self._send_command(
            CameraCommandCode.LIGHT_SHEET_MODE_DELAY_LINES,
            "CAMERA_LIGHT_SHEET_MODE_DELAY_LINES",
            params=[0, 0, 0, int(delay_lines), 0, 0, 0],
            value=0.0,
        )

    def set_trigger_mode(self, mode: int) -> dict:
        """Set the camera trigger mode (PCO values).

        2 = "external exposure start & software trigger", the vendor GUI's
        "Ext-Exp. Start" and what real ASLM experiments use.

        The server calls ``PCO_SetRecordingState(handle, 0)`` before this, so
        it stops recording as a side effect. Not a command to send mid-stack.
        """
        return self._send_command(
            CameraCommandCode.TRIGGER_MODE_SET,
            "CAMERA_TRIGGER_MODE_SET",
            params=[0, 0, 0, int(mode), 0, 0, 0],
            value=0.0,
        )

    def configure_light_sheet(
        self,
        *,
        line_time_ns: int,
        exposure_lines: int,
        delay_lines: int = 0,
        enabled: bool = True,
    ) -> dict:
        """Apply a complete light-sheet configuration, in a deliberate order.

        Ordered so the camera is never briefly running a slit geometry nobody
        asked for: the geometry is set first, the mode switched last. Turning
        it off reverses that, so the slit stops governing before the numbers
        move underneath it.

        Returns the first failure encountered rather than pressing on, because
        a half-applied light-sheet configuration still acquires -- it just
        acquires the wrong thing, which is the failure mode this whole area
        keeps producing.
        """
        steps = [
            ("line time", lambda: self.set_light_sheet_line_time(line_time_ns)),
            (
                "exposure lines",
                lambda: self.set_light_sheet_exposure_lines(exposure_lines),
            ),
            ("delay lines", lambda: self.set_light_sheet_delay_lines(delay_lines)),
        ]
        if enabled:
            steps.append(("mode on", lambda: self.set_light_sheet_mode(True)))
        else:
            steps.insert(0, ("mode off", lambda: self.set_light_sheet_mode(False)))

        for label, step in steps:
            result = step()
            if not result.get("success"):
                self.logger.error(
                    f"Light-sheet configuration failed at '{label}': "
                    f"{result.get('error', 'unknown error')}. The camera is now "
                    f"in a partly-applied state -- do not acquire."
                )
                return {"success": False, "failed_step": label, **result}

        self.logger.info(
            f"Light sheet {'on' if enabled else 'off'}: line time "
            f"{line_time_ns} ns, {exposure_lines} exposure line(s), "
            f"{delay_lines} delay line(s)"
        )
        return {"success": True}

    # ------------------------------------------------------------------ #
    # Light-sheet verification
    #
    # All four LIGHT_SHEET_MODE_* commands are write-only: the 3.0.0 server
    # header has no GET for any of them. So "did the command take effect?"
    # cannot be answered directly, only inferred from the three things the
    # camera WILL report -- readout time, trigger mode, and its own frame rate.
    # ------------------------------------------------------------------ #

    def get_readout_time_us(self) -> Optional[float]:
        """Sensor readout time in microseconds, or None if the camera won't say.

        The indirect read-back of the line time: a rolling shutter reads one row
        per line time, so ``readout / rows`` recovers it. A previous run of this
        query returned 24854.528 us at 2048 rows -- 12.136 us/row, which is the
        free-running floor and independently confirms the 12.207 us/row derived
        from the two frame-rate operating points.

        Returns None rather than raising: this is a diagnostic, and a camera
        that does not implement the query should not take down the caller.
        """
        try:
            result = self._query_command(
                CameraCommandCode.READ_OUT_TIME_GET, "CAMERA_READ_OUT_TIME_GET"
            )
        except Exception as exc:  # noqa: BLE001 - diagnostic path
            self.logger.warning(f"Readout time query failed: {exc}")
            return None
        if not result.get("success"):
            return None
        params = result.get("parsed", {}).get("params", [])
        if len(params) <= 3:
            return None
        # Microseconds in int32Data0, matching EXPOSURE_GET. The double `value`
        # field carries the sub-microsecond part when the server populates it.
        value = result.get("parsed", {}).get("value", 0.0)
        return float(value) if value else float(params[3])

    def get_reported_fps(self) -> Optional[float]:
        """The camera's own frame rate, which is NOT necessarily what it delivers.

        In an external trigger mode the camera reports the rate it would
        free-run at, because it cannot observe the master clock. Compare it with
        measured delivery (:mod:`py2flamingo.models.frame_delivery`) rather than
        building a workflow from it -- frame rate is stage speed.
        """
        try:
            result = self._query_command(CameraCommandCode.FPS_GET, "CAMERA_FPS_GET")
        except Exception as exc:  # noqa: BLE001 - diagnostic path
            self.logger.warning(f"FPS query failed: {exc}")
            return None
        if not result.get("success"):
            return None
        parsed = result.get("parsed", {})
        value = parsed.get("value", 0.0)
        if value:
            return float(value)
        params = parsed.get("params", [])
        return float(params[3]) if len(params) > 3 else None

    def get_trigger_mode(self) -> Optional[int]:
        """Current PCO trigger mode, or None if unavailable.

        The one light-sheet-adjacent setting with a real GET (0x300E). 2 is
        "external exposure start", which is what real ASLM runs use.
        """
        try:
            result = self._query_command(
                CameraCommandCode.TRIGGER_MODE_GET, "CAMERA_TRIGGER_MODE_GET"
            )
        except Exception as exc:  # noqa: BLE001 - diagnostic path
            self.logger.warning(f"Trigger mode query failed: {exc}")
            return None
        if not result.get("success"):
            return None
        params = result.get("parsed", {}).get("params", [])
        return int(params[3]) if len(params) > 3 else None

    def read_light_sheet_state(self, rows: int) -> Dict[str, Any]:
        """Everything the camera will admit about its current light-sheet state.

        Args:
            rows: AOI height, needed to turn readout time back into a line time.
                Pass the height actually in force, not the sensor height -- a
                cropped AOI reads out proportionally faster.

        Returns a dict whose values are None where the camera offers no answer.
        ``line_time_ns`` is derived, not reported, and is the only handle we
        have on the setting that governs the frame rate.
        """
        readout_us = self.get_readout_time_us()
        line_time_ns = None
        if readout_us and rows > 0:
            line_time_ns = readout_us * 1000.0 / rows
        return {
            "readout_time_us": readout_us,
            "line_time_ns": line_time_ns,
            "reported_fps": self.get_reported_fps(),
            "trigger_mode": self.get_trigger_mode(),
            "rows": rows,
        }

    def take_snapshot(self) -> None:
        """
        Take a single snapshot image.

        Triggers camera to capture one frame. The image data is typically
        sent via the live view socket (separate from command socket).

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> camera_service.take_snapshot()
            >>> # Wait for image data on live view socket
        """
        self.logger.info("Taking snapshot...")

        result = self._send_command(CameraCommandCode.SNAPSHOT, "CAMERA_SNAPSHOT")

        if not result["success"]:
            raise RuntimeError(
                f"Failed to take snapshot: {result.get('error', 'Unknown error')}"
            )

        self.logger.info("Snapshot command sent successfully")

    def start_live_view(self) -> None:
        """
        Start continuous image acquisition (live view mode).

        Camera will continuously capture and stream images via the
        live view socket until stop_live_view() is called.

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> camera_service.start_live_view()
            >>> # Process images from live view socket
            >>> camera_service.stop_live_view()
        """
        self.logger.info("Starting live view...")

        result = self._send_command(
            CameraCommandCode.LIVE_VIEW_START, "CAMERA_LIVE_VIEW_START"
        )

        if not result["success"]:
            raise RuntimeError(
                f"Failed to start live view: {result.get('error', 'Unknown error')}"
            )

        self.logger.info("Live view started successfully")

    def stop_live_view(self) -> None:
        """
        Stop continuous image acquisition.

        Stops the live view mode started by start_live_view().

        Raises:
            RuntimeError: If command fails or microscope not connected

        Example:
            >>> camera_service.stop_live_view()
        """
        self.logger.info("Stopping live view...")

        result = self._send_command(
            CameraCommandCode.LIVE_VIEW_STOP, "CAMERA_LIVE_VIEW_STOP"
        )

        if not result["success"]:
            raise RuntimeError(
                f"Failed to stop live view: {result.get('error', 'Unknown error')}"
            )

        self.logger.info("Live view stopped successfully")

    # ========================================================================
    # Live Data Streaming Methods
    # ========================================================================

    def set_image_callback(
        self, callback: Optional[Callable[[np.ndarray, ImageHeader], None]]
    ) -> None:
        """
        Set callback function for received images.

        Args:
            callback: Function called with (image_array, header) for each frame,
                     or None to clear callback

        Example:
            >>> def my_callback(image, header):
            ...     print(f"Frame {header.frame_number}: {image.shape}")
            >>> camera.set_image_callback(my_callback)
        """
        self._image_callback = callback

    def start_live_view_streaming(self, data_port: int = 53718) -> None:
        """
        Start live view with image data streaming.

        Uses the existing live socket (already connected to port 53718)
        instead of creating a new connection.

        Args:
            data_port: Port for image data (default: 53718) - kept for compatibility but unused

        Raises:
            RuntimeError: If already streaming or connection fails

        Example:
            >>> camera.set_image_callback(my_callback)
            >>> camera.start_live_view_streaming()
            >>> # Images will stream to callback
        """
        import time

        # Frame sizes from the stream are published to the config in sensor
        # pixels, which needs the binning; the receiver thread must not query.
        if getattr(self, "_binning", None) is None:
            try:
                self.get_binning()
            except Exception:  # noqa: BLE001 - live view matters more
                self.logger.debug("binning not read before live view", exc_info=True)

        with self._streaming_lock:
            if self._streaming:
                raise RuntimeError("Live view streaming already active")

            # Send START command on control port FIRST
            # This tells the microscope to start streaming on the live socket
            try:
                self.logger.info("Sending LIVE_VIEW_START command...")
                self.start_live_view()
            except Exception as e:
                self.logger.error(f"Failed to start live view: {e}")
                raise

            # Wait for microscope to start streaming (give it time to initialize camera)
            self.logger.info("Waiting for microscope to start streaming...")
            time.sleep(0.5)

            # Get or lazily create the live socket
            try:
                self._data_socket = self._get_or_connect_live_socket()
                self._data_socket.settimeout(5.0)

            except Exception as e:
                self.logger.error(f"Failed to access live socket: {e}")
                self._data_socket = None
                # Try to stop live view on microscope since we can't receive data
                try:
                    self.stop_live_view()
                except:
                    pass
                raise RuntimeError(
                    f"Live View failed: {e}\n\n"
                    "Is another program (e.g. the C++ GUI) using Live View?"
                )

            # Start streaming thread
            self._streaming = True
            self._data_thread = threading.Thread(
                target=self._data_receiver_loop, daemon=True, name="CameraDataReceiver"
            )
            self._data_thread.start()

            self.logger.info("Live view streaming started")

    def stop_live_view_streaming(self) -> None:
        """
        Stop live view streaming.

        Sends LIVE_VIEW_STOP command, stops background thread, and closes
        the live socket so a fresh connection is made on the next Start Live.

        Example:
            >>> camera.stop_live_view_streaming()
        """
        with self._streaming_lock:
            if not self._streaming:
                self.logger.warning("Live view streaming not active")
                return

            # Signal thread to stop
            self._streaming = False

        # Send STOP command
        try:
            self.stop_live_view()
        except Exception as e:
            self.logger.error(f"Error stopping live view: {e}")

        # Wait for thread to finish
        if self._data_thread and self._data_thread.is_alive():
            self._data_thread.join(timeout=2.0)

        # Clear local socket reference
        self._data_socket = None

        # Close the live socket so connect_live() creates a fresh one next time.
        # Without this, the socket goes stale after idle periods and the
        # microscope resets the connection on the next Start Live.
        self._close_live_socket()

        self.logger.info("Live view streaming stopped")

    def _close_live_socket(self) -> None:
        """Close the live socket and clear all cached references.

        Both tcp_connection and the connection service cache the live socket,
        so both must be cleared to force a fresh connection on next Start Live.
        """
        try:
            # Close the actual socket via tcp_connection
            if hasattr(self.connection, "tcp_connection") and hasattr(
                self.connection.tcp_connection, "disconnect_live"
            ):
                self.connection.tcp_connection.disconnect_live()
            # Clear connection service's cached reference(s) too
            if hasattr(self.connection, "_live_socket"):
                self.connection._live_socket = None
        except Exception as e:
            self.logger.warning(f"Error closing live socket: {e}")

    def ensure_data_receiver_running(self) -> None:
        """
        Start the data receiver thread without sending LIVE_VIEW_START.

        This is a "listen-only" mode for use during tile workflows where
        the workflow handles its own camera acquisition. Sending LIVE_VIEW_START
        between queued workflows crashes the server, so this method only sets up
        the socket reader thread to capture frames already being sent.

        No-op if already streaming.
        """
        with self._streaming_lock:
            if self._streaming:
                self.logger.debug("Data receiver already running, skipping")
                return

            # Get or lazily create the live socket
            try:
                self._data_socket = self._get_or_connect_live_socket()
                self._data_socket.settimeout(5.0)

            except Exception as e:
                self.logger.error(
                    f"Failed to access live socket for data receiver: {e}"
                )
                self._data_socket = None
                raise RuntimeError(f"Failed to access live socket: {e}")

            # Start streaming thread
            self._streaming = True
            self._data_thread = threading.Thread(
                target=self._data_receiver_loop, daemon=True, name="CameraDataReceiver"
            )
            self._data_thread.start()

            self.logger.info("Data receiver started (no LIVE_VIEW_START sent)")

    def stop_data_receiver(self) -> None:
        """
        Stop the data receiver thread without sending LIVE_VIEW_STOP.

        Counterpart to ensure_data_receiver_running(). Tears down the
        receiver thread but does not send any commands to the server.
        """
        with self._streaming_lock:
            if not self._streaming:
                self.logger.warning("Data receiver not active")
                return

            # Signal thread to stop
            self._streaming = False

        # Wait for thread to finish
        if self._data_thread and self._data_thread.is_alive():
            self._data_thread.join(timeout=2.0)
            if self._data_thread.is_alive():
                # Blocked in recv() (5 s timeout). Left alone it keeps reading
                # the live socket after the next receiver starts on it, the two
                # split the stream between them and neither assembles a frame
                # (Start Live after a snapshot or tile workflow showed nothing).
                # Close the socket, as stop_live_view_streaming does, so the
                # thread ends now; the next user reconnects on demand.
                self.logger.info(
                    "Data receiver still in recv(); closing the live socket so it stops"
                )
                self._close_live_socket()
                self._data_thread.join(timeout=2.0)
                if self._data_thread.is_alive():
                    self.logger.warning("Data receiver thread did not stop")

        self._data_socket = None

        self.logger.info("Stopped data receiver (no LIVE_VIEW_STOP sent)")

    def get_frame_rate(self) -> float:
        """
        Get current frame rate in FPS.

        Returns:
            Frame rate in frames per second, or 0 if not streaming

        Example:
            >>> fps = camera.get_frame_rate()
            >>> print(f"Current FPS: {fps:.1f}")
        """
        if len(self._frame_times) < 2:
            return 0.0

        # Calculate average from recent frame times
        time_diffs = [
            self._frame_times[i] - self._frame_times[i - 1]
            for i in range(1, len(self._frame_times))
        ]
        avg_diff = sum(time_diffs) / len(time_diffs)

        if avg_diff > 0:
            return 1.0 / avg_diff
        return 0.0

    def get_latest_frame(self, clear_buffer: bool = True) -> Optional[tuple]:
        """
        Get the latest frame from buffer.

        FRAME DROPPING STRATEGY:
        When clear_buffer=True (default), this method:
        1. Gets the most recent frame
        2. Clears all older frames from buffer
        3. Returns the latest frame for processing

        This ensures processing always works on fresh data and never
        gets stuck processing a backlog of old frames.

        Args:
            clear_buffer: If True, clear all accumulated frames after getting latest.
                         This prevents processing backlog and ensures display updates.

        Returns:
            Tuple of (image_array, header) or None if buffer empty

        Example:
            >>> # Get latest and drop accumulated frames
            >>> frame = camera.get_latest_frame(clear_buffer=True)
            >>> if frame:
            ...     image, header = frame
            ...     # Process this frame
            ...     # All older frames are now discarded
        """
        with self._frame_buffer_lock:
            if len(self._frame_buffer) == 0:
                return None

            # Get the newest frame (rightmost in deque)
            latest = self._frame_buffer[-1]

            if clear_buffer:
                # Clear the buffer to drop accumulated frames
                # This prevents processing backlog
                dropped_count = len(self._frame_buffer) - 1
                self._frame_buffer.clear()
                if dropped_count > 0:
                    self.logger.debug(f"Dropped {dropped_count} accumulated frames")

            return latest

    def drain_all_frames(self) -> list:
        """Get ALL buffered frames and clear buffer.

        Unlike get_latest_frame() which keeps only the newest,
        this returns every frame in the buffer. Used for tile
        workflow mode where each frame is a unique Z-plane.

        Returns:
            List of (image, header) tuples, oldest first
        """
        with self._frame_buffer_lock:
            frames = list(self._frame_buffer)
            self._frame_buffer.clear()
            return frames

    def prepend_frames(self, frames: list) -> None:
        """Put frames back at the front of the buffer.

        Used when bounded batch processing can't handle all drained
        frames in one timer tick. The remaining frames are returned
        to the buffer so they'll be processed on the next tick.

        Args:
            frames: List of (image, header) tuples to prepend
        """
        with self._frame_buffer_lock:
            existing = list(self._frame_buffer)
            self._frame_buffer.clear()
            for f in frames:
                self._frame_buffer.append(f)
            for f in existing:
                self._frame_buffer.append(f)

    def set_tile_mode_buffer(self, enabled: bool) -> None:
        """Switch to larger buffer for tile workflows where every frame matters.

        During tile workflows, the GUI thread may block on visualization transforms,
        preventing drain_all_frames() from being called. A larger buffer prevents
        frame loss during these stalls.

        Args:
            enabled: True to use large buffer (500 frames), False to restore default (20)
        """
        with self._frame_buffer_lock:
            frames = list(self._frame_buffer)
            new_maxlen = 500 if enabled else 20
            self._frame_buffer = deque(frames, maxlen=new_maxlen)
            if enabled:
                self._dropped_frame_count = 0
            self.logger.info(
                f"Frame buffer resized to maxlen={new_maxlen} "
                f"(tile_mode={'ON' if enabled else 'OFF'}, "
                f"preserved {len(frames)} frames)"
            )

    def _get_or_connect_live_socket(self) -> socket.socket:
        """Get the live socket, connecting it on-demand if needed.

        Tries to get an existing live socket from the connection service.
        If it's None (deferred connection), calls connect_live() to create it.

        Returns:
            The live imaging socket

        Raises:
            RuntimeError: If socket cannot be obtained
            OSError: If live port connection fails (e.g. port in use)
        """
        live_socket = None

        if hasattr(self.connection, "tcp_connection") and hasattr(
            self.connection.tcp_connection, "_live_socket"
        ):
            # MVCConnectionService path
            live_socket = self.connection.tcp_connection._live_socket
            if live_socket is None:
                # Lazy connect
                self.logger.info("Live socket not yet connected — connecting on demand")
                live_socket = self.connection.connect_live()
            ip = self.connection.tcp_connection._ip
            self.logger.info(f"Using live socket for image data ({ip}:53718)")

        else:
            raise RuntimeError("Cannot access live socket from connection service")

        if live_socket is None:
            raise RuntimeError("Live socket is not connected")

        return live_socket

    def _data_receiver_loop(self) -> None:
        """
        Background thread that receives image data from data socket.

        CRITICAL DESIGN: This thread ONLY receives and buffers frames.
        No processing, no callbacks, no delays - just fast acquisition.
        Downstream consumers pull from buffer and drop frames as needed.

        This ensures camera data is never blocked, preventing socket overflow.
        """
        import time

        self.logger.info("Data receiver thread started")
        self._rx_pushback.clear()
        self.logger.info(
            f"Waiting for image data on socket (timeout={self._data_socket.gettimeout()}s)..."
        )
        frames_received = 0
        consecutive_errors = 0
        last_log_time = time.time()

        while self._streaming:
            try:
                # Log every 2 seconds while waiting
                current_time = time.time()
                if current_time - last_log_time > 2.0:
                    self.logger.debug(
                        f"Still waiting for frames... (received {frames_received} so far)"
                    )
                    last_log_time = current_time

                header_bytes = self._receive_exact(self._data_socket, LIVE_HEADER_SIZE)
                if not header_bytes:
                    self.logger.warning("Connection closed by server")
                    break

                # Parse header
                header = ImageHeader.from_bytes(header_bytes)

                # A header that fails this is misread bytes, not a strange
                # frame: reshaping on it raises, and until 2026-08-27 that
                # killed the receiver thread for good.
                if not header.is_plausible():
                    header = self._resync_to_header(self._data_socket, header_bytes)
                    if header is None:
                        break

                if frames_received == 0:
                    self.logger.info(
                        f"First frame received! Size: {header.image_width}x{header.image_height}, {header.image_size} bytes"
                    )
                    # Cache the image size for later use when query returns 0x0,
                    # and publish it so FOV-derived sizing tracks the live AOI
                    # (incl. crops set on the Mac C++ side).
                    if header.image_width > 0 and header.image_height > 0:
                        self._note_image_size(header.image_width, header.image_height)
                        self.logger.debug(
                            f"Cached image size: {header.image_width}x{header.image_height}"
                        )

                # Read image data (16-bit pixels)
                image_data_bytes = self._receive_exact(
                    self._data_socket, header.image_size
                )
                if not image_data_bytes:
                    self.logger.warning("Connection closed while reading image data")
                    break

                # Convert to numpy array (16-bit unsigned)
                if len(image_data_bytes) != header.image_size:
                    self.logger.warning(
                        f"Short image payload: expected {header.image_size} "
                        f"bytes, got {len(image_data_bytes)} - dropping frame"
                    )
                    continue

                image_array = np.frombuffer(image_data_bytes, dtype=np.uint16)
                # Safe by construction: `is_plausible` established that
                # image_size == width * height * 2, and the length was just
                # checked against image_size. Shape is taken from the header
                # rather than assumed square, so a 1024x2048 AOI reshapes the
                # same way a 2048x2048 one does.
                image_array = image_array.reshape(
                    (header.image_height, header.image_width)
                )

                # Update frame rate tracking
                current_time = time.time()
                self._frame_times.append(current_time)
                if len(self._frame_times) > self._max_frame_history:
                    self._frame_times.pop(0)

                frames_received += 1
                consecutive_errors = 0

                if frames_received % 10 == 0:
                    self.logger.debug(f"Received {frames_received} frames")

                # Fast buffering: Just add to queue (deque handles overflow by dropping oldest)
                with self._frame_buffer_lock:
                    buf_len = len(self._frame_buffer)
                    buf_max = self._frame_buffer.maxlen
                    if buf_len >= buf_max:
                        self._dropped_frame_count += 1
                        # Dropping live frames is EXPECTED whenever the buffer
                        # isn't being drained as fast as it fills (e.g. the LED 2D
                        # overview only samples frames at sweep points), so keep
                        # this at DEBUG to avoid flooding the log. A genuine
                        # live-view stall still shows via the high-water-mark
                        # warning below in tile mode.
                        if self._dropped_frame_count % 50 == 1:
                            self.logger.debug(
                                f"Frame buffer full (maxlen={buf_max}), "
                                f"dropping oldest frame ({self._dropped_frame_count} total dropped)"
                            )
                    elif buf_max > 20 and buf_len >= int(buf_max * 0.8):
                        # High-water-mark warning: buffer is 80%+ full in tile mode
                        # This gives early visibility before frames are actually dropped
                        if buf_len % 50 == 0:  # Don't spam logs
                            self.logger.warning(
                                f"Frame buffer high-water: {buf_len}/{buf_max} "
                                f"({100 * buf_len // buf_max}% full) - "
                                f"GUI thread may be falling behind"
                            )
                    self._frame_buffer.append((image_array, header))

                # Optional: Trigger callback for notification (but don't do work in it!)
                # Callback should just signal that data is available, not process it
                if self._image_callback:
                    try:
                        # Pass notification that frame is ready
                        # Controller should pull from buffer, not process here
                        self._image_callback(image_array, header)
                    except Exception as e:
                        self.logger.error(f"Error in image callback: {e}")

            except socket.timeout:
                # Socket timeout - no data received within timeout period
                # This is normal if server isn't sending data yet
                self.logger.debug(
                    f"Socket timeout while waiting for data (received {frames_received} frames so far)"
                )
                continue

            except OSError as e:
                # The live socket was closed out from under this thread — almost
                # always a disconnect/reconnect tearing it down while the receiver
                # was still reading (e.g. WinError 10038 "not a socket"). That is a
                # teardown race, not a fault: exit quietly. Logging it as ERROR
                # here would fire a spurious ntfy alert and a traceback, even
                # though the actual connection loss is already reported by the
                # command/queue paths (and the reconnect by the recovery alert).
                if self._streaming:
                    self.logger.warning(
                        f"Live data socket closed during read "
                        f"(disconnect/reconnect in progress): {e}"
                    )
                break

            except Exception as e:
                # One malformed frame used to end the stream permanently, and
                # the only trace was this log line: live view froze on its last
                # good image and the LED overview quietly collected nothing.
                # Try to recover; give up only if the errors keep coming.
                if not self._streaming:
                    break

                consecutive_errors += 1
                self.logger.error(
                    f"Error in data receiver "
                    f"({consecutive_errors}/{self.MAX_CONSECUTIVE_ERRORS}): {e}"
                )
                import traceback

                self.logger.error(f"Traceback: {traceback.format_exc()}")

                if consecutive_errors >= self.MAX_CONSECUTIVE_ERRORS:
                    self.logger.error(
                        "Giving up on the live stream after "
                        f"{consecutive_errors} consecutive errors"
                    )
                    break

                if self._resync_to_header(self._data_socket, b"") is None:
                    break
                continue

        self.logger.info(
            f"Data receiver thread stopped (received {frames_received} frames)"
        )

    # Consecutive bad frames tolerated before the stream is abandoned. More
    # than one because a single glitch is worth recovering from; small because
    # a stream that cannot produce a valid frame is not going to start.
    MAX_CONSECUTIVE_ERRORS = 5

    # How far to hunt for the next real header before giving up. A framing
    # discrepancy is a handful of bytes per frame; anything past this is a
    # different problem and scanning further would just stall the thread.
    MAX_RESYNC_BYTES = 8192

    def _resync_to_header(
        self, sock: socket.socket, window: bytes
    ) -> Optional[ImageHeader]:
        """Slide forward until the bytes read as a real header again.

        The 2026-08-27 stream went out of step by exactly 8 bytes per frame:
        frame 1 read correctly, then every subsequent header landed two words
        early, so `image_height` came out holding the *previous* frame's
        `image_size` (2097152 = 1024x1024x2) and the reshape blew up. One bad
        frame then killed the receiver thread outright, which is why live view
        froze on its first image and an LED overview collected nothing for two
        hours.

        Those 8 bytes were the last two words of the server's 48-byte header,
        which this reader took for 40 (settled from the server source on
        2026-11-19; see ImageHeader). With the header read whole a clean stream
        never comes here; this stays for a stream that does lose framing, and
        still logs how many bytes it skipped.
        """
        scan = bytearray(window)
        skipped = 0

        while skipped <= self.MAX_RESYNC_BYTES:
            offset = 0
            while offset + LIVE_HEADER_SIZE <= len(scan):
                candidate = ImageHeader.from_bytes(
                    bytes(scan[offset : offset + LIVE_HEADER_SIZE])
                )
                if candidate.is_plausible():
                    self.logger.warning(
                        f"Live stream framing recovered after skipping "
                        f"{skipped + offset} byte(s): next frame is "
                        f"{candidate.image_width}x{candidate.image_height}. "
                        f"A steady non-zero skip means each frame occupies that "
                        f"many bytes more than the {LIVE_HEADER_SIZE}-byte header plus "
                        f"image_size this reader assumes."
                    )
                    leftover = scan[offset + LIVE_HEADER_SIZE :]
                    if leftover:
                        self._rx_pushback[0:0] = leftover
                    return candidate
                offset += 1

            skipped += offset
            del scan[:offset]

            chunk = sock.recv(4096)
            if not chunk:
                self.logger.warning("Connection closed while resynchronising")
                return None
            scan.extend(chunk)

        self.logger.error(
            f"Could not find a valid image header within "
            f"{self.MAX_RESYNC_BYTES} bytes - giving up on this stream"
        )
        return None

    def _receive_exact(self, sock: socket.socket, num_bytes: int) -> Optional[bytes]:
        """
        Receive exactly num_bytes from socket.

        Args:
            sock: Socket to read from
            num_bytes: Number of bytes to receive

        Returns:
            Bytes received, or None if connection closed

        Raises:
            socket.timeout: If receive times out
        """
        data = bytearray()

        # Bytes handed back by a resync are served before touching the socket,
        # so recovering alignment never costs us the frame we recovered into.
        pending = getattr(self, "_rx_pushback", None)
        if pending:
            take = min(num_bytes, len(pending))
            data.extend(pending[:take])
            del pending[:take]

        while len(data) < num_bytes:
            try:
                chunk = sock.recv(num_bytes - len(data))
                if not chunk:
                    return None  # Connection closed
                data.extend(chunk)
            except socket.timeout:
                raise  # Let caller handle timeout

        return bytes(data)
