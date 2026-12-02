"""
Connection view for managing microscope connection.

This module provides the ConnectionView widget for handling connection UI.
"""

import logging
import struct
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtWidgets import (
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from py2flamingo.resources import get_app_icon
from py2flamingo.views.widgets.colors import ERROR_COLOR, SUCCESS_COLOR


class ConnectionView(QWidget):
    """UI view for managing microscope connection.

    This widget provides UI components for:
    - Entering IP address and port
    - Connect/Disconnect buttons
    - Connection status display
    - Message/feedback display

    The view is dumb - all logic is handled by the controller.
    """

    # Signals
    connection_established = pyqtSignal()  # Emitted when TCP connection succeeds
    connection_closed = pyqtSignal()  # Emitted when disconnected from microscope
    # Fired when the background reader detects the socket has died. Carries
    # a reason string. Used internally to marshal the callback from the
    # reader thread onto the GUI thread via a queued signal.
    _connection_lost_detected = pyqtSignal(str)
    _connection_restored_detected = pyqtSignal()
    settings_loaded = (
        pyqtSignal()
    )  # Emitted after settings retrieval completes (position queries should wait for this)
    connection_error = pyqtSignal(
        str
    )  # Emitted when communication error occurs (e.g., settings retrieval failed)
    sample_view_requested = pyqtSignal()  # Emitted when user clicks "Open Sample View"

    def __init__(
        self,
        controller,
        config_manager=None,
        position_controller=None,
        workflow_service=None,
        camera_service=None,
    ):
        """Initialize connection view with controller.

        Args:
            controller: ConnectionController for handling business logic
            config_manager: Optional ConfigurationManager for loading configs
            position_controller: Optional PositionController for debug features
            workflow_service: Optional MVCWorkflowService for workflow testing
            camera_service: Optional CameraService, used only to report the
                firmware pixel size alongside the configured one in the
                settings readout (see ``_pixel_size_lines``)
        """
        super().__init__()
        self._controller = controller
        self._config_manager = config_manager
        self._position_controller = position_controller
        self._workflow_service = workflow_service
        self._camera_service = camera_service
        self._configurations = {}  # Map of name -> MicroscopeConfiguration
        self._logger = logging.getLogger(__name__)

        # "Save this one?" hint state. `_save_hint_dismissed_for` records the
        # (ip, port) the user already answered for, so connecting to a
        # different unsaved microscope can still offer it.
        self._save_hint_on = False
        self._save_hint_dismissed_for = None
        self._save_hint_timer = QTimer(self)
        self._save_hint_timer.setInterval(600)
        self._save_hint_timer.timeout.connect(self._on_save_hint_tick)

        self.setup_ui()

        # Load configurations if manager provided
        if self._config_manager:
            self._load_configurations()

        # Register for reactive connection-loss notifications. The
        # listener is called from the background reader thread, so we
        # route it through a Qt signal (emit is thread-safe) to marshal
        # the handling back onto the GUI thread.
        self._connection_lost_detected.connect(self._on_connection_lost_ui)
        self._connection_restored_detected.connect(self._on_connection_restored_ui)
        if hasattr(self._controller, "add_connection_lost_listener"):
            self._controller.add_connection_lost_listener(
                lambda reason: self._connection_lost_detected.emit(reason)
            )
        if hasattr(self._controller, "add_connection_restored_listener"):
            self._controller.add_connection_restored_listener(
                lambda: self._connection_restored_detected.emit()
            )

    def setup_ui(self) -> None:
        """Create and layout UI components."""
        layout = QVBoxLayout()

        # Configuration selection group (if manager provided)
        if self._config_manager:
            config_group = QGroupBox("Configuration")
            config_layout = QVBoxLayout()

            # Configuration selector
            selector_layout = QHBoxLayout()
            selector_layout.addWidget(QLabel("Select Config:"))

            self.config_combo = QComboBox()
            self.config_combo.addItem("-- Manual Entry --")
            self.config_combo.currentTextChanged.connect(self._on_config_selected)
            selector_layout.addWidget(self.config_combo)

            self.refresh_btn = QPushButton("Refresh")
            self.refresh_btn.clicked.connect(self._on_refresh_clicked)
            selector_layout.addWidget(self.refresh_btn)

            self.delete_btn = QPushButton("Delete")
            self.delete_btn.clicked.connect(self._on_delete_clicked)
            self.delete_btn.setEnabled(False)  # Initially disabled
            selector_layout.addWidget(self.delete_btn)

            config_layout.addLayout(selector_layout)

            # Microscope name display
            self.microscope_name_label = QLabel("Microscope: None")
            self.microscope_name_label.setStyleSheet("color: blue; font-style: italic;")
            config_layout.addWidget(self.microscope_name_label)

            # Save configuration section
            save_layout = QHBoxLayout()
            save_layout.addWidget(QLabel("Save as:"))

            self.config_name_input = QLineEdit()
            self.config_name_input.setPlaceholderText("Enter configuration name...")
            save_layout.addWidget(self.config_name_input)

            config_layout.addLayout(save_layout)

            config_group.setLayout(config_layout)
            layout.addWidget(config_group)

        # Connection parameters group
        connection_group = QGroupBox("Connection Parameters")
        connection_layout = QVBoxLayout()

        # IP address input
        ip_layout = QHBoxLayout()
        ip_label = QLabel("IP:")
        ip_label.setMinimumWidth(30)
        ip_layout.addWidget(ip_label)

        self.ip_input = QLineEdit()
        self.ip_input.setText("127.0.0.1")  # Default
        self.ip_input.setPlaceholderText("192.168.1.100")
        ip_layout.addWidget(self.ip_input)
        connection_layout.addLayout(ip_layout)

        # Port input
        port_layout = QHBoxLayout()
        port_label = QLabel("Port:")
        port_label.setMinimumWidth(30)
        port_layout.addWidget(port_label)

        self.port_input = QSpinBox()
        self.port_input.setRange(1, 65535)
        self.port_input.setValue(53717)  # Default
        port_layout.addWidget(self.port_input)
        connection_layout.addLayout(port_layout)

        connection_group.setLayout(connection_layout)
        layout.addWidget(connection_group)

        # Action buttons
        button_layout = QHBoxLayout()

        self.test_btn = QPushButton("Test Connection")
        self.test_btn.clicked.connect(self._on_test_clicked)
        button_layout.addWidget(self.test_btn)

        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        button_layout.addWidget(self.connect_btn)

        self.disconnect_btn = QPushButton("Disconnect")
        self.disconnect_btn.clicked.connect(self._on_disconnect_clicked)
        self.disconnect_btn.setEnabled(False)  # Initially disabled
        button_layout.addWidget(self.disconnect_btn)

        # Save configuration button (only if config manager available)
        if self._config_manager:
            self.save_config_btn = QPushButton("Save Configuration")
            self.save_config_btn.clicked.connect(self._on_save_config_clicked)
            button_layout.addWidget(self.save_config_btn)

        layout.addLayout(button_layout)

        # Sample View launcher (prominent button when connected)
        sample_view_layout = QHBoxLayout()
        self.sample_view_btn = QPushButton("Open Sample View")
        self.sample_view_btn.setToolTip(
            "Open integrated sample viewing interface (works without connection)"
        )
        self.sample_view_btn.setStyleSheet(
            "QPushButton { background-color: #2196F3; color: white; "
            "font-weight: bold; font-size: 10pt; padding: 6px; }"
        )
        self.sample_view_btn.clicked.connect(self._on_sample_view_clicked)
        # Always enabled — Sample View works without connection for visualization
        sample_view_layout.addWidget(self.sample_view_btn)
        layout.addLayout(sample_view_layout)

        # Status display
        self.status_label = QLabel("Status: Not connected")
        self.status_label.setStyleSheet("color: gray; font-weight: bold;")
        layout.addWidget(self.status_label)

        # Message display
        self.message_label = QLabel("")
        self.message_label.setWordWrap(True)
        self.message_label.setMinimumHeight(40)
        layout.addWidget(self.message_label)

        # Microscope settings readout group
        settings_group = QGroupBox("Microscope Settings")
        settings_layout = QVBoxLayout()

        # Text display with scrollbar for settings
        self.settings_display = QTextEdit()
        self.settings_display.setReadOnly(True)
        self.settings_display.setMinimumHeight(200)
        self.settings_display.setMaximumHeight(400)
        self.settings_display.setPlaceholderText(
            "Microscope settings will appear here after connection...\n\n"
            "This will show:\n"
            "• Stage limits and current position\n"
            "• Laser configurations\n"
            "• Objective and optical parameters\n"
            "• Image sensor settings\n"
            "• System status"
        )
        self.settings_display.setStyleSheet(
            "QTextEdit { font-family: 'Courier New', monospace; font-size: 10pt; }"
        )
        settings_layout.addWidget(self.settings_display)

        settings_group.setLayout(settings_layout)
        layout.addWidget(settings_group)

        # Add stretch to push everything to top
        layout.addStretch()

        self.setLayout(layout)

    def _on_connect_clicked(self) -> None:
        """Handle connect button click.

        Retrieves IP and port from UI inputs and calls controller.
        Displays result message and updates UI state.
        Pulls microscope settings and displays them.
        """
        ip = self.ip_input.text()
        port = self.port_input.value()

        self._logger.info(f"ConnectionView: Connect button clicked for {ip}:{port}")

        # Call controller
        success, message = self._controller.connect(ip, port)

        self._logger.info(
            f"ConnectionView: Connection result - success={success}, message={message}"
        )

        # Update UI
        self._show_message(message, is_error=not success)
        if success:
            self._update_status(connected=True)
            # Emit connection established signal FIRST
            # (so status indicator knows we're connected before checking for errors)
            self.connection_established.emit()
            self._logger.debug("ConnectionView: Emitted connection_established signal")
            # Pull and display microscope settings
            # (this will emit connection_error if retrieval fails)
            self._logger.info("ConnectionView: Calling _load_and_display_settings()")
            settings_ok = self._load_and_display_settings()
            if not settings_ok:
                self._logger.warning(
                    "ConnectionView: Settings retrieval failed - error state active"
                )
            # Reopen on this microscope next session, not on whichever profile
            # sorts first alphabetically.
            self._remember_connected_configuration(ip, port)
            # Is this the server build the app expects?
            self._report_server_build()
            # Connected to an address nobody saved? Offer to keep it.
            self._refresh_save_config_hint()

    def _on_disconnect_clicked(self) -> None:
        """Handle disconnect button click.

        The UI is put into the disconnected state whether or not there was
        anything to disconnect. "Not connected" comes back as a failure, and
        restoring the enabled state only on success meant that pressing
        Disconnect while nothing was held did nothing at all — the safety net
        for a view stuck in a state it cannot leave was itself a no-op.

        The message still reports what actually happened, so a real disconnect
        failure is not hidden.
        """
        success, message = self._controller.disconnect()
        self._show_message(message, is_error=not success)
        if success or not self._is_connected():
            self._update_status(connected=False)

    def _update_status(self, connected: bool) -> None:
        """Update UI state based on connection status.

        This method enables/disables buttons and input fields based on
        connection state, and updates the status label.

        Args:
            connected: True if connected, False otherwise
        """
        if connected:
            # Connected state
            self.status_label.setText("Status: Connected")
            self.status_label.setStyleSheet(
                f"color: {SUCCESS_COLOR}; font-weight: bold;"
            )
            self.connect_btn.setEnabled(False)
            self.disconnect_btn.setEnabled(True)
            self.ip_input.setEnabled(False)
            self.port_input.setEnabled(False)
        else:
            # Disconnected state
            self.status_label.setText("Status: Not connected")
            self.status_label.setStyleSheet("color: gray; font-weight: bold;")
            self.connect_btn.setEnabled(True)
            self.disconnect_btn.setEnabled(False)
            self.ip_input.setEnabled(True)
            self.port_input.setEnabled(True)
            self.connection_closed.emit()
            self._logger.debug("ConnectionView: Emitted connection_closed signal")
            # The hint is about the connection that just ended; a button still
            # pulsing over a disconnected panel is pointing at nothing.
            self._stop_save_config_hint()

    def _on_connection_lost_ui(self, reason: str) -> None:
        """React to a detected unexpected connection loss (GUI thread)."""
        self._logger.warning(f"ConnectionView: connection lost detected — {reason}")
        self.status_label.setText(f"Status: Connection lost ({reason})")
        self.status_label.setStyleSheet(f"color: {ERROR_COLOR}; font-weight: bold;")
        # Re-enable Connect so the user can reconnect manually.
        self.connect_btn.setEnabled(True)
        self.connect_btn.setText("Reconnect")
        self.disconnect_btn.setEnabled(False)
        self.ip_input.setEnabled(True)
        self.port_input.setEnabled(True)
        # Propagate to views (SampleView etc.) so they disable controls.
        self.connection_closed.emit()
        self._logger.debug(
            "ConnectionView: emitted connection_closed after detected loss"
        )

    def _on_connection_restored_ui(self) -> None:
        """React to a successful auto-reconnect (GUI thread)."""
        self._logger.info("ConnectionView: connection restored after reconnect")
        self.status_label.setText("Status: Connected")
        self.status_label.setStyleSheet(f"color: {SUCCESS_COLOR}; font-weight: bold;")
        self.connect_btn.setEnabled(False)
        self.connect_btn.setText("Connect")
        self.disconnect_btn.setEnabled(True)
        self.ip_input.setEnabled(False)
        self.port_input.setEnabled(False)
        self.connection_established.emit()
        # A reconnect can follow a server restart on different software.
        self._report_server_build()

    def _update_status_error(self, error_message: str) -> None:
        """Update UI state for a communication error, leaving the address editable.

        Reached when the socket opened but the microscope did not answer. The
        single most likely reason for that is the address being wrong — a
        different machine on the network answering on the same port looks
        exactly like this — so the address is the FIRST thing the user needs to
        change, not the last.

        It used to disable the IP and port here, reasoning that a TCP connection
        was still held. That stranded people: with a wrong-but-reachable IP
        entered, the fields locked on the first attempt and the only way back
        was restarting the app. Disconnect did not help either, because with no
        connection actually held it returned "Not connected" and the view only
        restores the enabled state on success.

        Args:
            error_message: Error message to display
        """
        self._logger.info(
            f"ConnectionView: Updating UI for error state: {error_message}"
        )
        self.status_label.setText(f"Status: {error_message}")
        self.status_label.setStyleSheet(f"color: {ERROR_COLOR}; font-weight: bold;")

        # Re-enable Connect to allow retry
        self.connect_btn.setEnabled(True)
        # Disconnect stays available to tear down a socket that may be held.
        self.disconnect_btn.setEnabled(True)
        # The address stays editable. Correcting it is the fix for this error.
        self.ip_input.setEnabled(True)
        self.port_input.setEnabled(True)
        # (sample_view_btn stays enabled — it works without connection)

    def _on_sample_view_clicked(self) -> None:
        """Handle Sample View button click - emit signal to open Sample View."""
        self._logger.info("Sample View button clicked")
        self.sample_view_requested.emit()

    def _show_message(self, message: str, is_error: bool = False) -> None:
        """Display feedback message with appropriate color coding.

        Args:
            message: Message text to display
            is_error: True for error (red-orange), False for success (blue)
        """
        self.message_label.setText(message)
        if is_error:
            self.message_label.setStyleSheet(f"color: {ERROR_COLOR};")
        else:
            self.message_label.setStyleSheet(f"color: {SUCCESS_COLOR};")

    def get_connection_info(self) -> Tuple[str, int]:
        """Get current IP and port from UI inputs.

        Returns:
            Tuple of (ip_address, port)
        """
        return self.ip_input.text(), self.port_input.value()

    def set_connection_info(self, ip: str, port: int) -> None:
        """Set IP and port in UI inputs.

        Args:
            ip: IP address to set
            port: Port number to set
        """
        self.ip_input.setText(ip)
        self.port_input.setValue(port)

    def clear_message(self) -> None:
        """Clear the message display."""
        self.message_label.setText("")

    def _on_test_clicked(self) -> None:
        """Handle test connection button click."""
        ip = self.ip_input.text()
        port = self.port_input.value()

        self._logger.info(
            f"ConnectionView: Test connection button clicked for {ip}:{port}"
        )

        # Test connection via controller
        success, message = self._controller.test_connection(ip, port)

        self._logger.info(
            f"ConnectionView: Test result - success={success}, message={message}"
        )

        # Display result
        self._show_message(message, is_error=not success)

        if not success:
            self._logger.warning("ConnectionView: Test failed, not loading settings")
            return

        # Settings can only be read over a LIVE connection, and a test
        # deliberately does not leave one: it opens a socket, confirms the
        # server answers, and closes it again. Asking for settings afterwards
        # always failed, so a SUCCESSFUL test reported "Communication Error"
        # and put the view into its error state — which is how a wrong address
        # got its fields locked on the very first attempt.
        if self._is_connected():
            self._logger.info("ConnectionView: Test successful, refreshing settings...")
            self._load_and_display_settings()
            return

        self._logger.info(
            "ConnectionView: Test successful; not connected, so settings were "
            "not read. Press Connect to open a session."
        )
        self.settings_display.setPlainText(
            f"{ip}:{port} answered.\n\n"
            "Settings are read over a live connection — press Connect to open "
            "one.\n\n"
            "Note that a successful test only means SOMETHING answered on that "
            "address and port. If Connect then reports a communication error, "
            "the address most likely belongs to a different machine."
        )
        self.settings_display.setStyleSheet(
            "QTextEdit { font-family: 'Courier New', monospace; font-size: 10pt; }"
        )

    def _is_connected(self) -> bool:
        """Is a live connection held right now?

        Asked of the controller rather than inferred from which widgets happen
        to be enabled — the enabled state is a consequence of the connection,
        not a record of it, and reading it backwards is how the view got stuck
        believing in a connection nothing was holding.
        """
        try:
            return bool(self._controller.get_connection_status().get("connected"))
        except Exception:
            self._logger.debug("Could not read connection status", exc_info=True)
            return False

    def send_debug_query(self, command_code: int, command_name: str) -> None:
        """Send a debug query command and display the parsed response.

        Args:
            command_code: Numeric command code to send
            command_name: Human-readable command name for display
        """
        from PyQt5.QtWidgets import (
            QDialog,
            QDialogButtonBox,
            QPushButton,
            QTextEdit,
            QVBoxLayout,
        )

        self._logger.info(
            f"Debug query button clicked for {command_name} ({command_code})"
        )

        # Check if position controller is available
        if not self._position_controller:
            self._show_message(
                "Debug feature not available (position controller not provided)",
                is_error=True,
            )
            return

        # Call debug query with selected command
        try:
            result = self._position_controller.debug_query_command(
                command_code, command_name
            )
        except Exception as e:
            self._logger.error(f"Error calling debug query: {e}", exc_info=True)
            self._show_message(f"Debug query failed: {e}", is_error=True)
            return

        # Create dialog to show results
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{command_name} Debug Query")
        dialog.setWindowIcon(get_app_icon())  # Use flamingo icon
        dialog.resize(700, 500)

        layout = QVBoxLayout()

        # Add instruction text
        instruction = QLabel(
            f"Raw response from {command_name} command (code {command_code}):"
        )
        instruction.setWordWrap(True)
        layout.addWidget(instruction)

        # Text area for results
        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setFont(QFont("Courier", 9))

        # Format the results
        if result.get("success"):
            text = "=" * 70 + "\n"
            text += "RESPONSE STRUCTURE\n"
            text += "=" * 70 + "\n\n"

            parsed = result.get("parsed", {})

            # Show response type
            response_type = parsed.get("response_type", "Unknown")
            text += f"Response Type:   {response_type}\n"
            text += f"Start Marker:    {parsed.get('start_marker', 'N/A')}\n"

            # Only show protocol fields if binary protocol
            if response_type == "Binary Protocol":
                command_code_val = parsed.get("command_code", 0)

                # For camera commands with simple value responses, show cleaner output
                if command_code_val == 12343:  # CAMERA_PIXEL_FIELD_OF_VIEW_GET
                    pixel_size_mm = parsed.get("value", 0.0)
                    text += f"RESULT: Pixel Field of View = {pixel_size_mm} mm\n"
                    text += f"        ({pixel_size_mm * 1000:.3f} micrometers per pixel)\n\n"
                    text += "This value indicates the physical size represented by each camera pixel.\n"

                # Show complete protocol structure breakdown
                text += f"\n{'=' * 70}\n"
                text += f"PROTOCOL STRUCTURE (128-byte binary format)\n"
                text += f"{'=' * 70}\n\n"

                params = parsed.get("params", [0] * 7)

                text += f"[Offset 0-3]   Start Marker:     {parsed.get('start_marker', 'N/A')}\n"
                text += f"[Offset 4-7]   Command Code:     {parsed.get('command_code', 'N/A')}\n"
                text += f"[Offset 8-11]  Status:           {parsed.get('status_code', 'N/A')}\n"
                text += f"\n"
                text += f"Command Parameters (7 x 4 bytes = 28 bytes):\n"
                text += f"[Offset 12-15] cmdBits0/Param[0]: {params[0] if len(params) > 0 else 'N/A'}\n"
                text += f"[Offset 16-19] cmdBits1/Param[1]: {params[1] if len(params) > 1 else 'N/A'}\n"
                text += f"[Offset 20-23] cmdBits2/Param[2]: {params[2] if len(params) > 2 else 'N/A'}\n"
                text += f"[Offset 24-27] cmdBits3/Param[3]: {params[3] if len(params) > 3 else 'N/A'}\n"
                text += f"[Offset 28-31] cmdBits4/Param[4]: {params[4] if len(params) > 4 else 'N/A'}\n"
                text += f"[Offset 32-35] cmdBits5/Param[5]: {params[5] if len(params) > 5 else 'N/A'}\n"
                text += f"[Offset 36-39] cmdBits6/Param[6]: {params[6] if len(params) > 6 else 'N/A'}\n"
                text += f"\n"
                text += (
                    f"[Offset 40-47] Value (double):   {parsed.get('value', 'N/A')}\n"
                )
                text += f"[Offset 48-51] addDataBytes:     {parsed.get('reserved', 'N/A')} (size of additional data)\n"
                text += f"[Offset 52-123] Data (72 bytes):  "

                # Show data field content - check for binary data first
                raw_response = result.get("raw_response", b"")
                if len(raw_response) >= 124:
                    data_field_bytes = raw_response[52:124]
                    # Check if contains non-zero data
                    if any(b != 0 for b in data_field_bytes):
                        # Show first 32 bytes as hex
                        hex_preview = " ".join(
                            f"{b:02X}" for b in data_field_bytes[:32]
                        )
                        text += f"Hex: {hex_preview}...\n"
                        # Try to show as string if printable
                        data_tail = parsed.get("data_tail_string", "")
                        if (
                            data_tail
                            and data_tail.strip("\x00")
                            and data_tail.isprintable()
                        ):
                            text += (
                                f"                         String: '{data_tail[:50]}'\n"
                            )
                    else:
                        text += f"(all zeros/null)\n"
                else:
                    # Fallback to old behavior
                    data_tail = parsed.get("data_tail_string", "")
                    if data_tail and data_tail.strip("\x00"):
                        text += f"'{data_tail[:50]}...'\n"
                    else:
                        text += f"(all zeros/null)\n"

                text += f"[Offset 124-127] End Marker:     0xFEDC4321\n"

                # Show additional data if present (CRITICAL - often contains the key information)
                add_data_bytes = parsed.get("reserved", 0)
                if add_data_bytes > 0:
                    text += f"\n{'=' * 70}\n"
                    text += f"ADDITIONAL DATA ({add_data_bytes} bytes)\n"
                    text += f"{'=' * 70}\n\n"

                    additional_data = parsed.get("additional_data", b"")
                    additional_data_str = parsed.get("additional_data_string", "")

                    if additional_data:
                        # Show as hex
                        hex_str = " ".join(f"{b:02X}" for b in additional_data)
                        text += f"Hex: {hex_str}\n\n"

                        # Try to interpret as different types
                        text += "Possible interpretations:\n"

                        # As string
                        if (
                            additional_data_str
                            and additional_data_str != "<binary data>"
                        ):
                            text += f"  String: '{additional_data_str}'\n"

                        # As integers
                        if len(additional_data) >= 4:
                            try:
                                int32_val = struct.unpack("<i", additional_data[:4])[0]
                                uint32_val = struct.unpack("<I", additional_data[:4])[0]
                                text += f"  First 4 bytes as int32: {int32_val}\n"
                                text += f"  First 4 bytes as uint32: {uint32_val}\n"
                            except:
                                pass

                        if len(additional_data) >= 2:
                            try:
                                int16_val = struct.unpack("<h", additional_data[:2])[0]
                                uint16_val = struct.unpack("<H", additional_data[:2])[0]
                                text += f"  First 2 bytes as int16: {int16_val}\n"
                                text += f"  First 2 bytes as uint16: {uint16_val}\n"
                            except:
                                pass

                        text += "\n"
                    else:
                        text += "  (Failed to read additional data from socket)\n\n"
            else:
                text += f"\nNote: Microscope returned text data, not binary protocol.\n"
                text += f"\nResponse preview (last 200 chars):\n"
                text += f"  {repr(parsed.get('data_tail_string', '')[:200])}\n"

            # Show full data only if it's substantial text (not binary)
            full_data = parsed.get("full_data", "")
            if (
                full_data
                and len(full_data) > 100
                and not full_data.startswith("<Binary")
            ):
                text += f"\n{'=' * 70}\n"
                text += f"FULL DATA ({parsed.get('data_length', 0)} characters)\n"
                text += f"{'=' * 70}\n\n"
                # Show first 3000 chars (should be enough for most data)
                display_length = min(len(full_data), 3000)
                text += full_data[:display_length]
                if len(full_data) > 3000:
                    text += f"\n\n... (truncated for display, {len(full_data)} total characters)"
                text += "\n"

            text += "\n" + "=" * 70 + "\n"
            text += result.get("interpretation", "")
            text += "\n" + "=" * 70 + "\n"

        else:
            error_type = result.get("error", "Unknown error")

            if error_type == "timeout":
                # Special handling for timeout - means command not implemented
                text = "=" * 70 + "\n"
                text += "COMMAND TIMEOUT - NO RESPONSE FROM MICROSCOPE\n"
                text += "=" * 70 + "\n\n"
                text += result.get(
                    "timeout_explanation", "Timeout waiting for response"
                )
                text += "\n\n" + "=" * 70 + "\n"
                text += "SAFE COMMANDS TO TEST:\n"
                text += "=" * 70 + "\n"
                text += "These commands query status without moving the stage:\n\n"
                text += "1. SYSTEM_STATE_GET (40967)\n"
                text += "   - Should return current system state (idle, busy, etc.)\n\n"
                text += "2. STAGE_MOTION_STOPPED (24592)\n"
                text += "   - Checks if stage motion has stopped\n\n"
                text += "3. COMMON_SCOPE_SETTINGS (4103)\n"
                text += "   - Different from LOAD, might query current settings\n\n"
                text += "Ask maintainer which commands are actually implemented.\n"
            else:
                text = "ERROR:\n" + error_type

        text_edit.setPlainText(text)
        layout.addWidget(text_edit)

        # Add copy to clipboard button
        button_box = QDialogButtonBox()
        copy_btn = QPushButton("Copy to Clipboard")
        copy_btn.clicked.connect(lambda: self._copy_to_clipboard(text))
        button_box.addButton(copy_btn, QDialogButtonBox.ActionRole)
        close_btn = button_box.addButton(QDialogButtonBox.Close)
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(button_box)

        dialog.setLayout(layout)
        dialog.exec_()

    def _copy_to_clipboard(self, text: str) -> None:
        """Copy text to clipboard."""
        from PyQt5.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        clipboard.setText(text)
        self._show_message("Copied to clipboard", is_error=False)

    def save_settings_to_microscope(self) -> None:
        """Save settings to microscope (tests SCOPE_SETTINGS_SAVE command).

        Sends current settings file back to microscope to verify
        the command is implemented.
        """
        from pathlib import Path

        from PyQt5.QtWidgets import QMessageBox

        self._logger.info("Save Settings button clicked")

        # Check if position controller is available
        if not self._position_controller:
            self._show_message("Save settings feature not available", is_error=True)
            return

        # Check if settings file exists
        settings_path = Path("microscope_settings") / "ScopeSettings.txt"
        if not settings_path.exists():
            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Warning)
            msg.setWindowTitle("Settings File Not Found")
            msg.setText("Cannot find ScopeSettings.txt")
            msg.setInformativeText(
                "Please connect and load settings first.\n"
                "The settings file will be created when you connect."
            )
            msg.exec_()
            return

        # Confirm with user
        confirm = QMessageBox.question(
            self,
            "Confirm Save Settings",
            "This will send the current settings file back to the microscope.\n\n"
            "This tests the SCOPE_SETTINGS_SAVE command (4104).\n\n"
            "Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )

        if confirm != QMessageBox.Yes:
            return

        # Read settings file
        try:
            with open(settings_path, "rb") as f:
                settings_data = f.read()
            self._logger.info(f"Read {len(settings_data)} bytes from {settings_path}")
        except Exception as e:
            self._logger.error(f"Failed to read settings file: {e}")
            self._show_message(f"Failed to read settings: {e}", is_error=True)
            return

        # Send command
        try:
            result = self._position_controller.debug_save_settings(settings_data)

            # Show result dialog
            msg = QMessageBox(self)
            if result.get("success"):
                msg.setIcon(QMessageBox.Information)
                msg.setWindowTitle("Save Settings Success")
                msg.setText("SCOPE_SETTINGS_SAVE command succeeded!")
                msg.setInformativeText(
                    f"Sent {len(settings_data)} bytes to microscope.\n\n"
                    f"Response:\n{result.get('message', 'Command acknowledged')}"
                )
                self._logger.info("Settings saved successfully")
            else:
                msg.setIcon(QMessageBox.Critical)
                msg.setWindowTitle("Save Settings Failed")
                msg.setText("SCOPE_SETTINGS_SAVE command failed")
                msg.setInformativeText(f"Error: {result.get('error', 'Unknown error')}")
                self._logger.error(f"Save settings failed: {result.get('error')}")

            msg.exec_()

        except Exception as e:
            self._logger.error(f"Error saving settings: {e}", exc_info=True)
            self._show_message(f"Save failed: {e}", is_error=True)

    def _on_config_selected(self, config_name: str) -> None:
        """Handle configuration selection from dropdown.

        Args:
            config_name: Name of selected configuration
        """
        if config_name == "-- Manual Entry --":
            self.microscope_name_label.setText("Microscope: Manual Entry")
            # Disable delete button for manual entry
            if hasattr(self, "delete_btn"):
                self.delete_btn.setEnabled(False)
            return

        # Load configuration
        config = self._configurations.get(config_name)
        if config:
            # Update UI with configuration values
            self.ip_input.setText(config.ip_address)
            self.port_input.setValue(config.port)
            self.microscope_name_label.setText(f"Microscope: {config.name}")
            self._show_message(f"Loaded configuration: {config.name}", is_error=False)

            # Enable delete button for saved configurations
            if hasattr(self, "delete_btn"):
                self.delete_btn.setEnabled(True)

            # This address is saved by definition now, so nothing to offer.
            self._refresh_save_config_hint()

    def _on_refresh_clicked(self) -> None:
        """Handle refresh button click - reload configurations."""
        self._load_configurations()
        self._show_message("Configurations refreshed", is_error=False)

    def _on_delete_clicked(self) -> None:
        """Handle delete button click - delete selected configuration."""
        config_name = self.config_combo.currentText()

        # Don't allow deleting manual entry
        if config_name == "-- Manual Entry --":
            self._show_message("Cannot delete manual entry", is_error=True)
            return

        # Confirm deletion
        from PyQt5.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            self,
            "Delete Configuration",
            f"Are you sure you want to delete configuration '{config_name}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )

        if reply == QMessageBox.No:
            return

        # Delete configuration via controller
        success, message = self._controller.delete_configuration(config_name)

        # Display result
        self._show_message(message, is_error=not success)

        if success:
            # Refresh configurations to update dropdown
            self._load_configurations()

            # Select manual entry
            self.config_combo.setCurrentText("-- Manual Entry --")

    # ------------------------------------------------------------------ #
    # "Save this one?" hint for an address that is not a saved configuration
    # ------------------------------------------------------------------ #

    def _remember_connected_configuration(self, ip: str, port: int) -> None:
        """Record which saved profile this successful connection used.

        Matched on IP *and* port, unlike :meth:`_is_saved_address`: this picks
        one profile to reopen on, so two entries pointing at the same machine on
        different ports must not be treated as interchangeable. An address that
        matches no saved profile records nothing, leaving the previous choice
        standing rather than clearing it.
        """
        manager = self._config_manager
        if manager is None or not hasattr(manager, "set_last_used"):
            return

        target_ip = str(ip).strip()
        for name, config in self._configurations.items():
            if str(getattr(config, "ip_address", "")).strip() == target_ip and int(
                getattr(config, "port", -1)
            ) == int(port):
                try:
                    manager.set_last_used(name)
                except Exception as e:  # never break a good connection over this
                    self._logger.warning(
                        f"Could not remember configuration '{name}': {e}"
                    )
                return

    def _is_saved_address(self, ip: str) -> bool:
        """Is this IP already one of the saved configurations?

        Matched on IP alone. The question being asked is "do I already have
        this microscope?", and a saved entry pointing at the same machine
        answers it whatever port is in the box.
        """
        if not ip:
            return True  # nothing typed: nothing to offer to save
        target = ip.strip()
        for config in self._configurations.values():
            if str(getattr(config, "ip_address", "")).strip() == target:
                return True
        return False

    def _refresh_save_config_hint(self) -> None:
        """Flash Save Configuration when the live address is not saved anywhere.

        Only while connected, and only for an address the user has not already
        dismissed the hint for: connecting to a *different* unsaved microscope
        is a fresh occasion to offer it, but the same one is nagging.
        """
        button = getattr(self, "save_config_btn", None)
        if button is None:
            return

        ip = self.ip_input.text()
        dismissed = self._save_hint_dismissed_for == (
            ip.strip(),
            self.port_input.value(),
        )
        if self._is_connected() and not self._is_saved_address(ip) and not dismissed:
            self._start_save_config_hint()
        else:
            self._stop_save_config_hint()

    def _start_save_config_hint(self) -> None:
        if not self._save_hint_timer.isActive():
            self._save_hint_on = True
            self._paint_save_config_hint(True)
            self._save_hint_timer.start()

    def _stop_save_config_hint(self) -> None:
        self._save_hint_timer.stop()
        self._save_hint_on = False
        self._paint_save_config_hint(False)

    def _on_save_hint_tick(self) -> None:
        self._save_hint_on = not self._save_hint_on
        self._paint_save_config_hint(self._save_hint_on)

    def _paint_save_config_hint(self, highlight: bool) -> None:
        """Outline only — the button keeps its native look between pulses.

        An outline rather than a fill: this is a suggestion for later, not the
        action the user came here to do, and it sits in a row beside Connect.
        """
        button = getattr(self, "save_config_btn", None)
        if button is None:
            return
        if highlight:
            button.setStyleSheet(
                "QPushButton { border: 2px solid #FFB300; border-radius: 4px; "
                "padding: 4px 10px; }"
            )
        else:
            button.setStyleSheet("")

    def _dismiss_save_config_hint(self) -> None:
        """Stop hinting for this address; pressing the button is acknowledgement.

        Recorded against the address rather than as a one-shot flag, so the
        hint can still appear for the next unsaved microscope. Dismissed on the
        press itself, not on a successful save: if the save is rejected for a
        missing name the user is already reading that message, and a button
        still pulsing underneath it adds nothing.
        """
        self._save_hint_dismissed_for = (
            self.ip_input.text().strip(),
            self.port_input.value(),
        )
        self._stop_save_config_hint()

    def _on_save_config_clicked(self) -> None:
        """Handle save configuration button click.

        Saves the current IP and port as a named configuration.
        """
        # Pressing it is the acknowledgement, so stop the hint here rather than
        # on a successful save.
        self._dismiss_save_config_hint()

        # Get configuration name from input
        config_name = self.config_name_input.text().strip()

        if not config_name:
            self._show_message("Please enter a configuration name", is_error=True)
            return

        # Get current IP and port
        ip = self.ip_input.text()
        port = self.port_input.value()

        # Save configuration via controller
        success, message = self._controller.save_configuration(config_name, ip, port)

        # Display result
        self._show_message(message, is_error=not success)

        if success:
            # Clear the name input
            self.config_name_input.clear()

            # Refresh configurations to show the new one
            self._load_configurations()

            # Select the newly saved configuration in the dropdown
            if hasattr(self, "config_combo"):
                index = self.config_combo.findText(config_name)
                if index >= 0:
                    self.config_combo.setCurrentIndex(index)

    def _load_configurations(self) -> None:
        """Load available configurations from config manager."""
        if not self._config_manager:
            return

        try:
            # Discover configurations
            configs = self._config_manager.discover_configurations()

            # Clear existing
            self._configurations.clear()
            if hasattr(self, "config_combo"):
                self.config_combo.clear()
                self.config_combo.addItem("-- Manual Entry --")

            # Add to combo box
            for config in configs:
                self._configurations[config.name] = config
                if hasattr(self, "config_combo"):
                    self.config_combo.addItem(config.name)

            self._refresh_save_config_hint()

            # Try to select default
            default_config = self._config_manager.get_default_configuration()
            if default_config and hasattr(self, "config_combo"):
                index = self.config_combo.findText(default_config.name)
                if index >= 0:
                    self.config_combo.setCurrentIndex(index)

        except Exception as e:
            if hasattr(self, "message_label"):
                self._show_message(
                    f"Error loading configurations: {str(e)}", is_error=True
                )

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable all interactive components.

        Args:
            enabled: True to enable, False to disable
        """
        # Only enable inputs if not connected
        if enabled and not self.disconnect_btn.isEnabled():
            self.ip_input.setEnabled(True)
            self.port_input.setEnabled(True)
            self.connect_btn.setEnabled(True)
            self.test_btn.setEnabled(True)
            if hasattr(self, "config_combo"):
                self.config_combo.setEnabled(True)
                self.refresh_btn.setEnabled(True)
                self.config_name_input.setEnabled(True)
                self.save_config_btn.setEnabled(True)
        elif not enabled:
            self.ip_input.setEnabled(False)
            self.port_input.setEnabled(False)
            self.connect_btn.setEnabled(False)
            self.disconnect_btn.setEnabled(False)
            self.test_btn.setEnabled(False)
            if hasattr(self, "config_combo"):
                self.config_combo.setEnabled(False)
                self.refresh_btn.setEnabled(False)
                self.config_name_input.setEnabled(False)
                self.save_config_btn.setEnabled(False)

    def _load_and_display_settings(self) -> bool:
        """Load microscope settings and display them in the text area.

        Returns:
            True if settings were loaded successfully, False otherwise.
        """
        self._logger.info("ConnectionView: _load_and_display_settings() called")

        try:
            # Get settings from controller
            self._logger.debug(
                "ConnectionView: Calling controller.get_microscope_settings()"
            )
            settings = self._controller.get_microscope_settings()

            self._logger.info(
                f"ConnectionView: Received settings - type={type(settings)}, is_none={settings is None}"
            )

            if settings:
                self._logger.info(
                    f"ConnectionView: Settings has {len(settings)} top-level keys"
                )
                # Format settings for display
                formatted_text = self._format_settings(settings)
                self._logger.debug(
                    f"ConnectionView: Formatted text length: {len(formatted_text)} chars"
                )
                self.settings_display.setPlainText(formatted_text)
                self.settings_display.setStyleSheet(
                    "QTextEdit { font-family: 'Courier New', monospace; "
                    "font-size: 10pt; background-color: #f0f0f0; }"
                )
                self._logger.info(
                    "ConnectionView: Settings display updated successfully"
                )
                # Emit settings_loaded signal - position queries should wait for this
                self.settings_loaded.emit()
                self._logger.debug("ConnectionView: Emitted settings_loaded signal")
                return True
            else:
                self._logger.warning(
                    "ConnectionView: No settings returned from controller"
                )
                error_msg = (
                    "Failed to retrieve microscope settings (timeout or no response)"
                )
                self.settings_display.setPlainText(error_msg)
                self.settings_display.setStyleSheet(
                    f"QTextEdit {{ font-family: 'Courier New', monospace; "
                    f"font-size: 10pt; color: {ERROR_COLOR}; }}"
                )
                # Update button states for error condition
                self._update_status_error("Communication Error")
                # Emit error signal to update status indicator
                self.connection_error.emit("Settings retrieval failed")
                return False

        except Exception as e:
            error_msg = f"Error loading settings: {str(e)}"
            self._logger.error(f"ConnectionView: {error_msg}", exc_info=True)
            self.settings_display.setPlainText(error_msg)
            self.settings_display.setStyleSheet(
                f"QTextEdit {{ font-family: 'Courier New', monospace; "
                f"font-size: 10pt; color: {ERROR_COLOR}; }}"
            )
            # Update button states for error condition
            self._update_status_error("Communication Error")
            # Emit error signal to update status indicator
            self.connection_error.emit("Communication error")
            return False

    def _server_build_verdict(self):
        """The connection service's verdict on the server build, or None."""
        from py2flamingo.core.server_layout import BuildVerdict

        service = getattr(self._controller, "_service", None)
        verdict = getattr(service, "server_build_verdict", None)
        return verdict if isinstance(verdict, BuildVerdict) else None

    def _server_build_lines(self) -> List[str]:
        """The server build, and whether it is the expected one, for the
        settings readout. Never raises."""
        verdict = self._server_build_verdict()
        if verdict is None:
            return []
        lines = [("!! " if verdict.is_problem else "") + verdict.headline]
        if verdict.detail:
            lines.extend(verdict.detail.split("\n"))
        lines.append("")
        return lines

    def _report_server_build(self) -> None:
        """After every connect: say whether the server is the build this app
        expects. A build the app does not know gets a warning window (not
        modal, so it cannot block a reconnect); an older known build gets a
        line in the message area."""
        verdict = self._server_build_verdict()
        if verdict is None:
            return
        if verdict.is_problem:
            self._logger.warning(f"{verdict.headline}. {verdict.detail}")
            self._show_message(verdict.headline, is_error=True)
            from PyQt5.QtWidgets import QMessageBox

            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Server software not recognized")
            box.setText(verdict.headline)
            box.setInformativeText(verdict.detail)
            box.setModal(False)
            box.setAttribute(Qt.WA_DeleteOnClose)
            box.show()
            self._server_build_box = box
        elif verdict.level == "older":
            self._show_message(f"Connected. {verdict.headline}", is_error=False)
        else:
            self._logger.info(verdict.headline)

    def _pixel_size_lines(self) -> List[str]:
        """Pixel size, and a mismatch notice, for the settings readout.

        Every tile grid the client draws or scans derives from one pixel size
        (py2flamingo.configs.fov). Two sources exist — the calibration-aware
        hardware config, which wins, and the firmware's magnification-derived
        value — and they can drift apart without anything visibly breaking
        until a tile grid comes out the wrong size.

        Reported here, once, at connection: a mismatch is a property of how the
        scope is configured, not of any one acquisition, so this is where the
        user can actually see it and act on it. Never raises — a diagnostics
        line must not be able to break the settings readout.
        """
        try:
            from py2flamingo.configs.fov import compare_pixel_size_sources

            # compare_pixel_size_sources() reads `app.camera_service`; this view
            # is handed the service directly, so wrap it in that shape.
            report = compare_pixel_size_sources(
                SimpleNamespace(camera_service=self._camera_service)
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.debug("pixel-size report unavailable: %r", exc)
            return []

        lines = [report.summary()]
        if report.objective_mag:
            lines.append(f"Objective: {report.objective_mag:.4g}x")
        warning = report.warning()
        if warning:
            lines.append("")
            lines.append("!! " + warning)
            self._logger.warning(warning)
        lines.append("")
        return lines

    def _format_settings(self, settings: Dict[str, Any]) -> str:
        """Format microscope settings dictionary into readable text.

        Args:
            settings: Dictionary containing microscope settings

        Returns:
            Formatted string for display
        """
        lines = []
        lines.append("=" * 60)
        lines.append("MICROSCOPE SETTINGS")
        lines.append("=" * 60)
        lines.append("")
        lines.extend(self._server_build_lines())
        lines.extend(self._pixel_size_lines())

        # Helper function to format nested dictionaries
        def format_section(data: Any, indent: int = 0) -> List[str]:
            result = []
            indent_str = "  " * indent

            if isinstance(data, dict):
                for key, value in data.items():
                    if isinstance(value, dict):
                        result.append(f"{indent_str}{key}:")
                        result.extend(format_section(value, indent + 1))
                    elif isinstance(value, (list, tuple)):
                        result.append(
                            f"{indent_str}{key}: {', '.join(map(str, value))}"
                        )
                    else:
                        result.append(f"{indent_str}{key}: {value}")
            else:
                result.append(f"{indent_str}{data}")

            return result

        # Format all sections
        for section_name, section_data in settings.items():
            lines.append(f"[{section_name}]")
            lines.append("-" * 60)
            lines.extend(format_section(section_data, indent=1))
            lines.append("")

        lines.append("=" * 60)

        return "\n".join(lines)
