"""XY Pixel Calibrator dialog.

Measures the true sample-plane pixel size by moving the stage by known deltas
and cross-correlating the resulting microscope live frames (MicroManager-style).
Reports the X/Y pixel size and the camera-vs-stage rotation, saves the result,
and optionally patches the stale config values.

The sweep runs in a worker thread so the UI stays responsive; the live frame is
cached from ``camera_controller.new_image`` on the main thread and read by the
worker between moves.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import numpy as np
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from py2flamingo.models.data.pixel_calibration_models import PixelCalibration
from py2flamingo.services.pixel_calibration_service import PixelCalibrationService
from py2flamingo.services.window_geometry_manager import PersistentDialog

logger = logging.getLogger(__name__)


class _SweepWorker(QThread):
    """Runs the calibration sweep off the UI thread."""

    progress = pyqtSignal(str, float)
    finished_ok = pyqtSignal(object)  # PixelCalibration
    failed = pyqtSignal(str)

    def __init__(self, dialog: "PixelCalibratorDialog", params: dict):
        super().__init__()
        self._dlg = dialog
        self._params = params

    def run(self):
        try:
            svc = self._dlg.service
            cal = svc.run_sweep(
                move_relative=self._dlg._move_relative,
                get_position=self._dlg._get_axis,
                grab_frame=self._grab_frame,
                settle=lambda: time.sleep(self._params["settle_s"]),
                progress=lambda m, f: self.progress.emit(m, f),
                nominal_move_um=self._params["nominal_move_um"],
                initial_pixel_um=self._params["initial_pixel_um"],
                quality_threshold=self._params["quality_threshold"],
                frames_to_average=self._params["frames_to_average"],
                refine=self._params["refine"],
                max_move_um=self._params["max_move_um"],
                get_limits=self._dlg._get_limits,
            )
            self.finished_ok.emit(cal)
        except Exception as e:  # noqa: BLE001 - surface to UI
            # Expected, user-actionable failures (e.g. not enough travel) get a
            # clean one-line log + a dialog; the traceback stays at debug level.
            logger.error("Pixel calibration sweep failed: %s", e)
            logger.debug("sweep failure traceback", exc_info=True)
            self.failed.emit(str(e))

    def _grab_frame(self) -> np.ndarray:
        """Return the latest cached live frame, waiting briefly for a fresh one."""
        deadline = time.time() + 5.0
        while time.time() < deadline:
            frame = self._dlg._latest_frame
            if frame is not None:
                return np.asarray(frame)
            time.sleep(0.05)
        raise RuntimeError("No live frame received — is Live View running?")


class PixelCalibratorDialog(PersistentDialog):
    """Dialog to measure XY pixel size via stage-move / image-shift."""

    def __init__(self, app=None, parent=None):
        super().__init__(parent=parent, window_id="PixelCalibrator")
        self.app = app
        self.setWindowTitle("XY Pixel Calibrator")
        self.setMinimumSize(720, 640)

        self.service = PixelCalibrationService()
        self._latest_frame: Optional[np.ndarray] = None
        self._worker: Optional[_SweepWorker] = None
        # True once *we* started live view (so we can restore the prior state on
        # close instead of leaving the system half-changed: live view running
        # with the light source the user wasn't aware we left it in).
        self._started_live_view = False
        self._result: Optional[PixelCalibration] = self.service.calibration

        self._setup_ui()
        self._connect_signals()
        self._refresh_firmware_reference()
        if self._result is not None:
            self._show_result(self._result)
        self._update_button_states()

    # ================================================================
    # UI
    # ================================================================

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        info = QLabel(
            "Focus a textured sample, then run the sweep. The stage is moved by "
            "known small steps and the image shift is measured to compute the "
            "true XY pixel size (and camera rotation)."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        # Live preview
        self._preview = QLabel("No live frame — start Live View from the main window.")
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setMinimumSize(360, 270)
        self._preview.setStyleSheet(
            "background:#202020; color:#aaa; border:1px solid #444;"
        )
        layout.addWidget(self._preview, alignment=Qt.AlignCenter)

        # Parameters
        params = QGroupBox("Sweep parameters")
        form = QFormLayout(params)
        self._auto_move = QCheckBox("Auto (size from current pixel estimate)")
        self._auto_move.setChecked(True)
        self._auto_move.toggled.connect(self._on_auto_toggled)
        form.addRow(self._auto_move)
        self._move_spin = QDoubleSpinBox()
        self._move_spin.setRange(0.1, 5000.0)
        self._move_spin.setValue(50.0)
        self._move_spin.setSuffix(" µm nominal move")
        self._move_spin.setEnabled(False)
        form.addRow("Move size:", self._move_spin)
        self._quality_spin = QDoubleSpinBox()
        self._quality_spin.setRange(0.0, 1.0)
        self._quality_spin.setSingleStep(0.05)
        self._quality_spin.setValue(0.30)
        self._quality_spin.setToolTip(
            "Minimum normalized cross-correlation (0–1) between the reference and "
            "the moved frame for a step to be used. Real samples typically score "
            "~0.5–0.7; lower this if good steps are being dropped."
        )
        form.addRow("Min quality:", self._quality_spin)
        self._settle_spin = QDoubleSpinBox()
        self._settle_spin.setRange(0.0, 5.0)
        self._settle_spin.setSingleStep(0.1)
        self._settle_spin.setValue(0.5)
        self._settle_spin.setSuffix(" s settle")
        form.addRow("Settle:", self._settle_spin)
        self._max_move_spin = QDoubleSpinBox()
        self._max_move_spin.setRange(0.0, 20000.0)
        self._max_move_spin.setSingleStep(50.0)
        self._max_move_spin.setValue(600.0)
        self._max_move_spin.setSuffix(" µm max move")
        self._max_move_spin.setToolTip(
            "Hard ceiling on how far the sweep moves the stage from its start "
            "position. The sweep only pushes content toward the edge of the SAME "
            "frame (a fraction of one field of view), but this bounds the "
            "pathological case where a stale pixel-size guess would over-size the "
            "first move. 0 = no cap."
        )
        form.addRow("Max move:", self._max_move_spin)
        self._frames_spin = QSpinBox()
        self._frames_spin.setRange(1, 16)
        self._frames_spin.setValue(3)
        self._frames_spin.setSuffix(" frames")
        self._frames_spin.setToolTip(
            "Frames averaged at each position to cut shot noise (only helps if "
            "the live feed delivers fresh frames between grabs)."
        )
        form.addRow("Average:", self._frames_spin)
        self._refine_check = QCheckBox("Two-stage refine (track large moves)")
        self._refine_check.setChecked(True)
        self._refine_check.setToolTip(
            "After a rough pass, drive the image content far toward the frame "
            "edges and measure each shift by feature tracking. The long lever "
            "arm makes the pixel size much more precise and repeatable "
            "(MicroManager-style). Disable for a quick rough-only estimate."
        )
        form.addRow(self._refine_check)
        self._firmware_label = QLabel("Firmware pixel size: —")
        form.addRow(self._firmware_label)
        layout.addWidget(params)

        # Run
        self._run_btn = QPushButton("▶  Run Calibration Sweep")
        self._run_btn.setStyleSheet(
            "QPushButton{background:#2e7d32;color:white;font-weight:bold;padding:8px;}"
            "QPushButton:disabled{background:#555;}"
        )
        self._run_btn.clicked.connect(self._on_run)
        layout.addWidget(self._run_btn)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)
        layout.addWidget(self._progress)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        # Results
        res = QGroupBox("Result")
        rlayout = QVBoxLayout(res)
        self._result_label = QLabel("No calibration yet.")
        self._result_label.setWordWrap(True)
        rlayout.addWidget(self._result_label)
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["axis", "dx (µm)", "dy (µm)", "shift x (px)", "shift y (px)", "quality"]
        )
        self._table.setMaximumHeight(170)
        rlayout.addWidget(self._table)
        layout.addWidget(res, stretch=1)

        # Actions
        actions = QHBoxLayout()
        self._save_btn = QPushButton("Save Calibration")
        self._save_btn.clicked.connect(self._on_save)
        actions.addWidget(self._save_btn)
        self._patch_btn = QPushButton("Patch Configs…")
        self._patch_btn.clicked.connect(self._on_patch)
        actions.addWidget(self._patch_btn)
        actions.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        actions.addWidget(close_btn)
        layout.addLayout(actions)

    def _connect_signals(self):
        cc = self._camera_controller()
        if cc is not None and hasattr(cc, "new_image"):
            try:
                cc.new_image.connect(self._on_new_image)
            except Exception:
                logger.warning("Could not connect to camera new_image signal")

    # ================================================================
    # Service accessors
    # ================================================================

    def _camera_controller(self):
        return getattr(self.app, "camera_controller", None) if self.app else None

    def _camera_service(self):
        return getattr(self.app, "camera_service", None) if self.app else None

    def _movement_controller(self):
        return getattr(self.app, "movement_controller", None) if self.app else None

    def _position_controller(self):
        mc = self._movement_controller()
        return getattr(mc, "position_controller", None) if mc else None

    def _is_connected(self) -> bool:
        if self.app is None:
            return False
        try:
            cs = getattr(self.app, "connection_service", None)
            if cs and hasattr(cs, "is_connected"):
                return cs.is_connected()
            cm = getattr(self.app, "connection_model", None)
            if cm and hasattr(cm, "connected"):
                return cm.connected
        except Exception:
            pass
        return False

    def _move_relative(self, axis: str, delta_mm: float) -> None:
        mc = self._movement_controller()
        if mc is None:
            raise RuntimeError("Movement controller unavailable")
        mc.move_relative(axis, delta_mm, verify=True)

    def _get_axis(self, axis: str) -> float:
        mc = self._movement_controller()
        if mc is None:
            raise RuntimeError("Movement controller unavailable")
        val = mc.get_position(axis)
        if val is None:
            raise RuntimeError(f"Could not read stage {axis} position")
        return float(val)

    def _get_limits(self, axis: str):
        """Soft limits ``(min_mm, max_mm)`` for an axis, or None if unavailable.

        Lets the sweep plan moves that stay within the stage range instead of
        commanding an out-of-bounds move (which the stage layer hard-rejects).
        """
        mc = self._movement_controller()
        pc = getattr(mc, "position_controller", None) if mc else None
        if pc is None:
            return None
        try:
            lim = pc.get_stage_limits().get(axis.lower())
            if lim is not None:
                return (float(lim["min"]), float(lim["max"]))
        except Exception:  # noqa: BLE001 - unknown limits -> caller falls back
            return None
        return None

    # ================================================================
    # Live frame
    # ================================================================

    def _on_new_image(self, image: np.ndarray, header=None):
        self._latest_frame = image
        self._update_preview(image)

    def _update_preview(self, image: np.ndarray):
        try:
            arr = np.asarray(image)
            if arr.ndim > 2:
                arr = arr.reshape(-1, *arr.shape[-2:]).mean(axis=0)
            lo, hi = np.percentile(arr, (1, 99))
            if hi <= lo:
                hi = lo + 1
            disp = np.clip((arr - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
            disp = np.ascontiguousarray(disp)
            h, w = disp.shape
            qimg = QImage(disp.data, w, h, w, QImage.Format_Grayscale8)
            pix = QPixmap.fromImage(qimg).scaled(
                self._preview.width(),
                self._preview.height(),
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            self._preview.setPixmap(pix)
        except Exception as e:  # noqa: BLE001
            logger.debug("preview update failed: %s", e)

    def _refresh_firmware_reference(self):
        cs = self._camera_service()
        if cs is None or not self._is_connected():
            return
        try:
            mm_per_px = cs.get_pixel_field_of_view()
            if mm_per_px:
                um = mm_per_px * 1000.0
                self._firmware_label.setText(
                    f"Firmware pixel size: {um:.4f} µm/px "
                    f"(from reported magnification — the value we aim to improve)"
                )
        except Exception as e:  # noqa: BLE001
            logger.debug("firmware pixel size unavailable: %s", e)

    # ================================================================
    # Run / results
    # ================================================================

    def _on_auto_toggled(self, checked: bool):
        self._move_spin.setEnabled(not checked)

    def _initial_pixel_um(self) -> Optional[float]:
        cs = self._camera_service()
        if cs is None:
            return None
        try:
            mm_per_px = cs.get_pixel_field_of_view()
            return mm_per_px * 1000.0 if mm_per_px else None
        except Exception:
            return None

    def _on_run(self):
        if not self._is_connected():
            QMessageBox.warning(
                self, "Not connected", "Connect to the microscope first."
            )
            return
        # The saved calibration is the size of one SENSOR pixel, and the app
        # scales it by the binning. Measured on binned frames it would be
        # scaled twice.
        cs = self._camera_service()
        try:
            binning = cs.get_binning() if cs is not None else (1, 1)
        except Exception:  # noqa: BLE001
            binning = (1, 1)
        if tuple(binning) != (1, 1):
            QMessageBox.warning(
                self,
                "Binning is on",
                f"The camera is at {binning[0]}x{binning[1]} binning. Set it to "
                "1x1 (Live Viewer, Binning) before calibrating the pixel size.",
            )
            return
        # Ensure live view is running so frames arrive. Remember that we were the
        # one to start it, so we can restore the prior state when the dialog
        # closes (see _restore_camera_state).
        cc = self._camera_controller()
        if cc is not None and not cc.is_live_view_active():
            try:
                cc.start_live_view()
                self._started_live_view = True
            except Exception as e:  # noqa: BLE001
                QMessageBox.warning(
                    self,
                    "Live View",
                    f"Could not start Live View (is the live port in use?):\n{e}",
                )
                return
        if self._latest_frame is None:
            QMessageBox.information(
                self,
                "Waiting for image",
                "No live frame yet. Start Live View and ensure the sample is in "
                "focus, then run again.",
            )
            return

        params = {
            "nominal_move_um": (
                None if self._auto_move.isChecked() else self._move_spin.value()
            ),
            "initial_pixel_um": self._initial_pixel_um(),
            "quality_threshold": self._quality_spin.value(),
            "settle_s": self._settle_spin.value(),
            "frames_to_average": self._frames_spin.value(),
            "refine": self._refine_check.isChecked(),
            "max_move_um": self._max_move_spin.value() or None,
        }
        self._run_btn.setEnabled(False)
        self._progress.setVisible(True)
        self._progress.setValue(0)
        self._worker = _SweepWorker(self, params)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_progress(self, msg: str, frac: float):
        self._status.setText(msg)
        self._progress.setValue(int(frac * 100))

    def _on_finished(self, cal: PixelCalibration):
        self._result = cal
        self._progress.setVisible(False)
        self._run_btn.setEnabled(True)
        self._show_result(cal)
        self._update_button_states()

    def _on_failed(self, err: str):
        self._progress.setVisible(False)
        self._run_btn.setEnabled(True)
        self._status.setText("Failed.")
        QMessageBox.critical(self, "Calibration failed", err)

    def _show_result(self, cal: PixelCalibration):
        text = (
            f"<b>Pixel size:  X = {cal.pixel_size_x_um:.4f}   "
            f"Y = {cal.pixel_size_y_um:.4f} µm/px</b>  "
            f"(mean {cal.mean_pixel_size_um:.4f})<br>"
            f"Rotation: {cal.rotation_deg:.2f}°   "
            f"Shear: {cal.shear_deg:.2f}°   "
            f"Anisotropy: {cal.anisotropy:.3f}<br>"
            f"Residual: {cal.residual_px:.2f} px   "
            f"Points: {cal.n_points}   Min quality: {cal.min_quality:.2f}"
        )
        text += self._magnification_html(cal)
        self._result_label.setText(text)
        self._table.setRowCount(len(cal.moves))
        for r, m in enumerate(cal.moves):
            vals = [
                m.axis,
                f"{m.dx_mm * 1000:.2f}",
                f"{m.dy_mm * 1000:.2f}",
                f"{m.shift_x_px:.2f}",
                f"{m.shift_y_px:.2f}",
                f"{m.quality:.2f}",
            ]
            for c, v in enumerate(vals):
                self._table.setItem(r, c, QTableWidgetItem(str(v)))

    def _magnification_html(self, cal: PixelCalibration) -> str:
        """A magnification / FOV block for the result label, or '' on failure.

        Turns the measured pixel size into the magnification to enter on the
        acquisition server (whose automatic tiling needs it to space tiles
        correctly) plus the resulting field of view.
        """
        try:
            rep = self.service.magnification_report(cal)
        except Exception as e:  # noqa: BLE001 - report is advisory, never fatal
            logger.debug("magnification report unavailable: %s", e)
            return ""
        prev = rep["previous_objective_magnification"]
        prev_str = f"  (was {prev:.3f})" if prev else ""
        wpx, hpx = rep["aoi_px"]
        return (
            "<br><br><b>Magnification (for the acquisition server)</b><br>"
            f"Objective lens magnification: <b>{rep['objective_magnification']:.3f}×</b>"
            f"{prev_str}<br>"
            f"<span style='color:#888'>System magnification "
            f"{rep['system_magnification']:.3f}× "
            f"(sensor {rep['sensor_pixel_um']:.3f} µm, tube/ref "
            f"{rep['tube_ratio']:.3f})</span><br>"
            f"Field of view @ {wpx}×{hpx} px AOI: "
            f"{rep['fov_x_mm']:.4f} × {rep['fov_y_mm']:.4f} mm<br>"
            f"<span style='color:#888'>Full sensor: "
            f"{rep['full_sensor_fov_x_mm']:.4f} × "
            f"{rep['full_sensor_fov_y_mm']:.4f} mm</span>"
        )

    # ================================================================
    # Save / patch
    # ================================================================

    def _on_save(self):
        if self._result is None:
            return
        try:
            self.service.save(self._result)
            # If an optics mismatch had blocked acquisition, a calibration saved
            # for the current optics should clear it.
            guard = getattr(self.app, "optics_guard", None) if self.app else None
            if guard is not None:
                try:
                    guard.note_calibration_saved()
                except Exception:
                    logger.debug("optics guard re-check failed", exc_info=True)
            QMessageBox.information(
                self, "Saved", f"Calibration saved to\n{self.service._file}"
            )
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", str(e))

    def _on_patch(self):
        if self._result is None:
            return
        try:
            patches = self.service.propose_config_patch(self._result)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Patch failed", str(e))
            return
        if not patches:
            QMessageBox.information(self, "Nothing to patch", "No config files found.")
            return

        # The back-computed objective magnification we'll also push to the
        # scope so future acquisitions stamp the calibrated value.
        mag_patch = next(
            (p for p in patches if p["key"] == "objective_magnification"), None
        )
        new_mag = mag_patch["new"] if mag_patch else None
        push_to_scope = new_mag is not None and self._is_connected()

        lines = ["The following config values will be updated:\n"]
        for p in patches:
            fname = p["file"].split("/")[-1]
            lines.append(
                f"• {fname}: {p['key']}\n    {p['old']} → {p['new']}\n    {p['note']}"
            )
        if push_to_scope:
            lines.append(
                f"• Microscope: Objective lens magnification → {new_mag}\n"
                "    Saved to the scope (SCOPE_SETTINGS_SAVE) so future\n"
                "    acquisitions record the calibrated magnification."
            )
        elif new_mag is not None:
            lines.append(
                "• Microscope: NOT updated (not connected). Connect and re-run\n"
                "    the patch, or use 'Save Settings to Microscope', so future\n"
                "    acquisitions record the calibrated magnification."
            )
        lines.append("\nA .bak backup is written before any change. Proceed?")
        reply = QMessageBox.question(
            self,
            "Patch config files",
            "\n".join(lines),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            written = self.service.apply_config_patch(patches)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Patch failed", str(e))
            return

        scope_line = ""
        if push_to_scope:
            ok, msg = self._push_magnification_to_scope(new_mag)
            scope_line = f"\n\nMicroscope: {msg}"
            if not ok:
                logger.warning("Pushing magnification to scope failed: %s", msg)

        # Both paths above rewrite inputs to get_hardware_config() — the YAML's
        # objective_magnification, and the local ScopeSettings.txt. Without
        # dropping the cache the process keeps serving the pre-patch
        # magnification, pixel size and optics_signature, so the optics guard
        # goes on reasoning about a scope state that no longer exists on disk.
        try:
            from py2flamingo.configs.config_loader import invalidate_hardware_config

            invalidate_hardware_config()
        except Exception:  # noqa: BLE001 - never fail the patch over this
            logger.debug("Could not invalidate hardware config", exc_info=True)

        QMessageBox.information(
            self,
            "Configs patched",
            "Updated:\n" + "\n".join(written) + scope_line + "\n\n"
            "Restart the app for hardware-config changes to take effect.",
        )

    def _push_magnification_to_scope(self, new_mag: float):
        """Write the calibrated objective magnification into the local
        ScopeSettings.txt and push it to the microscope so future acquisitions
        record it. Returns ``(ok: bool, message: str)``.
        """
        from pathlib import Path

        sp = Path("microscope_settings") / "ScopeSettings.txt"
        if not sp.exists():
            return (
                False,
                "ScopeSettings.txt not found — connect and load settings first.",
            )
        pc = self._position_controller()
        if pc is None or not hasattr(pc, "debug_save_settings"):
            return False, "no scope connection available."
        try:
            data = self.service.update_scope_settings_magnification(sp, new_mag)
        except Exception as e:  # noqa: BLE001
            return False, f"could not update ScopeSettings.txt: {e}"
        try:
            result = pc.debug_save_settings(data)
        except Exception as e:  # noqa: BLE001
            return False, f"SCOPE_SETTINGS_SAVE failed: {e}"
        if result.get("success"):
            return True, f"objective magnification set to {new_mag} on the scope."
        return False, f"scope rejected the save: {result.get('error', 'unknown error')}"

    def _update_button_states(self):
        has_result = self._result is not None
        self._save_btn.setEnabled(has_result)
        self._patch_btn.setEnabled(has_result)
        self._run_btn.setEnabled(self._is_connected())

    def _restore_camera_state(self) -> None:
        """Leave the camera/illumination as we found it.

        If the calibrator started live view, stop it on the way out. Going
        through ``stop_live_view`` also disables the light sources and emits the
        ``state_changed`` / ``preview_disabled`` signals, so the Live Viewer,
        Sample View live toggle, and the laser/LED panels all resync to a clean,
        consistent state — rather than being left showing "live + LED on" while
        the hardware is actually half-off.
        """
        if not self._started_live_view:
            return
        self._started_live_view = False
        cc = self._camera_controller()
        try:
            if cc is not None and cc.is_live_view_active():
                logger.info("Pixel calibrator: stopping the live view it started")
                cc.stop_live_view()
        except Exception:  # noqa: BLE001 - cleanup must not raise on close
            logger.debug("could not restore camera state on close", exc_info=True)

    def closeEvent(self, event):
        try:
            if self._worker is not None and self._worker.isRunning():
                self._worker.wait(2000)
        except Exception:
            pass
        # Stop consuming live frames and restore the pre-calibration state so the
        # Live Viewer / Sample View reflect reality after the dialog closes.
        cc = self._camera_controller()
        if cc is not None and hasattr(cc, "new_image"):
            try:
                cc.new_image.disconnect(self._on_new_image)
            except Exception:
                pass
        self._restore_camera_state()
        super().closeEvent(event)
