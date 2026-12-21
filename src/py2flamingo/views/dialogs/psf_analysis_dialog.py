"""PSF Analysis dialog: resolution and light-sheet thickness from bead stacks.

The only file that couples the app to the ``psf_analysis`` package (the package
has no app or Qt imports).

Flow: add Flamingo acquisition folders and/or bead image files. Each Z stack
(tile, channel, illumination side) becomes a row showing its voxel size and the
file it came from. Run analyzes the checked stacks on a worker thread, then
shows a comparison per stack, the beads, each bead's fits, and the light-sheet
thickness across the field for each wavelength and illumination side.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from py2flamingo.psf_analysis import PSFSettings, write_csv
from py2flamingo.psf_analysis.batch import (
    StackInput,
    analyze_stack,
    inputs_from_paths,
    sheet_profiles,
)
from py2flamingo.psf_analysis.sheet import sheet_points
from py2flamingo.services.window_geometry_manager import PersistentDialog

logger = logging.getLogger(__name__)

_IMAGE_FILTER = "Bead images (*.tif *.tiff *.npy);;TIFF (*.tif *.tiff);;NumPy (*.npy);;All files (*)"


def _fmt(v, nd=2) -> str:
    return f"{v:.{nd}f}" if v is not None else "-"


class _AnalysisWorker(QThread):
    """Analyzes stacks one after another off the UI thread."""

    progress = pyqtSignal(int, int, str)  # done, total, label
    stack_done = pyqtSignal(int, object)  # index, PSFResult or None
    stack_failed = pyqtSignal(int, str)
    all_done = pyqtSignal()

    def __init__(self, stacks, voxel_overrides, settings, parent=None):
        super().__init__(parent)
        self._stacks = stacks
        self._overrides = voxel_overrides
        self._settings = settings
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        total = len(self._stacks)
        for i, stack in enumerate(self._stacks):
            if self._stop:
                break
            self.progress.emit(i, total, stack.label)
            try:
                result = analyze_stack(stack, self._settings, self._overrides[i])
                self.stack_done.emit(i, result)
            except Exception as exc:  # shown in the stack table
                logger.error("PSF analysis failed for %s", stack.label, exc_info=True)
                self.stack_failed.emit(i, str(exc))
        self.all_done.emit()


class PSFAnalysisDialog(PersistentDialog):
    """Extensions > PSF Analysis."""

    def __init__(self, app=None, parent=None):
        super().__init__(parent=parent)
        self.app = app
        self.setWindowTitle("PSF Analysis")
        self.resize(1150, 760)

        self._stacks: List[StackInput] = []
        self._results: List = []
        self._worker: Optional[_AnalysisWorker] = None
        self._running = False
        self._last_dir = str(Path.home())

        self._build_ui()
        self._xy_um.valueChanged.connect(self._update_run_enabled)
        self._z_um.valueChanged.connect(self._update_run_enabled)
        self._override_cb.toggled.connect(self._update_run_enabled)
        self._update_run_enabled()

    # ------------------------------------------------------------------ build
    def _build_ui(self):
        outer = QVBoxLayout(self)
        split = QSplitter(Qt.Vertical)
        top = QWidget()
        root = QVBoxLayout(top)
        root.setContentsMargins(0, 0, 0, 0)
        split.addWidget(top)
        outer.addWidget(split, stretch=1)

        # --- Inputs ---
        in_box = QGroupBox("Bead stacks")
        in_layout = QVBoxLayout(in_box)
        btns = QHBoxLayout()
        add_acq = QPushButton("Add acquisition folder…")
        add_acq.setToolTip(
            "A Flamingo acquisition folder. Every tile, channel and illumination\n"
            "side becomes one stack; pixel size and Z step come from its metadata."
        )
        add_acq.clicked.connect(self._on_add_folder)
        add_img = QPushButton("Add bead image…")
        add_img.setToolTip("A TIFF, NumPy or Zarr bead stack.")
        add_img.clicked.connect(self._on_add_images)
        clear = QPushButton("Clear")
        clear.clicked.connect(self._on_clear)
        for b in (add_acq, add_img, clear):
            btns.addWidget(b)
        btns.addStretch(1)
        in_layout.addLayout(btns)
        self._stack_table = QTableWidget(0, 5)
        self._stack_table.setHorizontalHeaderLabels(
            ["Analyze", "Stack", "Z step", "Pixel size", "Cautions"]
        )
        self._stack_table.itemChanged.connect(self._update_run_enabled)
        self._stack_table.setMinimumHeight(150)  # about four rows
        in_layout.addWidget(self._stack_table)
        root.addWidget(in_box, stretch=1)

        # --- Parameters ---
        params_box = QGroupBox("Parameters")
        form = QFormLayout(params_box)
        self._xy_um = self._spin(
            0.0,
            100.0,
            4,
            " µm",
            "not set",
            "Pixel size for stacks whose metadata does not give one.",
        )
        self._z_um = self._spin(
            0.0,
            1000.0,
            4,
            " µm",
            "not set",
            "Z step for stacks whose metadata does not give one.",
        )
        vox_row = QHBoxLayout()
        vox_row.addWidget(QLabel("Pixel size"))
        vox_row.addWidget(self._xy_um)
        vox_row.addWidget(QLabel("Z step"))
        vox_row.addWidget(self._z_um)
        self._override_cb = QCheckBox("Use for every stack, ignoring metadata")
        vox_row.addWidget(self._override_cb)
        vox_row.addStretch(1)
        form.addRow("Voxel size:", vox_row)

        self._window_um = self._spin(
            1.0, 100.0, 1, " µm", None, "Crop window in X and Y around each bead.", 6.0
        )
        self._axial_um = self._spin(
            2.0,
            500.0,
            1,
            " µm",
            None,
            "Crop window in Z. The axial profile of a light-sheet bead\n"
            "is several µm wide, so this is much longer than the XY window.",
            30.0,
        )
        self._sheet_um = self._spin(
            2.0,
            200.0,
            1,
            " µm",
            None,
            "XY square over which each bead's light is summed per plane\n"
            "for the light-sheet thickness. It must hold the bead's\n"
            "defocused light at the ends of the Z window; a bead whose\n"
            "thickness still grows over a 1.5x larger square is flagged.",
            15.0,
        )
        win_row = QHBoxLayout()
        for label, w in (
            ("XY", self._window_um),
            ("Z", self._axial_um),
            ("Sheet summing", self._sheet_um),
        ):
            win_row.addWidget(QLabel(label))
            win_row.addWidget(w)
        win_row.addStretch(1)
        form.addRow("Windows:", win_row)

        self._min_dist = QSpinBox()
        self._min_dist.setRange(1, 500)
        self._min_dist.setValue(10)
        self._min_dist.setSuffix(" px")
        self._min_dist.setToolTip(
            "Minimum distance between detected peaks, in XY pixels;\n"
            "the same physical distance is used along Z."
        )
        self._threshold_rel = self._spin(
            0.0,
            1.0,
            2,
            "",
            None,
            "Detection threshold as a fraction of the intensity range.",
            0.2,
        )
        self._threshold_rel.setSingleStep(0.05)
        self._min_sep = self._spin(
            0.0,
            1000.0,
            1,
            " µm",
            None,
            "Reject a bead with any detected neighbor closer than this.",
            10.0,
        )
        det_row = QHBoxLayout()
        for label, w in (
            ("Peak distance", self._min_dist),
            ("Threshold", self._threshold_rel),
            ("Min bead separation", self._min_sep),
        ):
            det_row.addWidget(QLabel(label))
            det_row.addWidget(w)
        det_row.addStretch(1)
        form.addRow("Detection:", det_row)

        self._bead_um = self._spin(
            0.0,
            10.0,
            3,
            " µm",
            "none",
            "Bead diameter. Its own size is removed from the reported\n"
            "FWHM (bead-corrected columns): 175 nm beads change a 0.8 µm\n"
            "lateral FWHM by under 1%.",
        )
        self._sheet_axis = QComboBox()
        self._sheet_axis.addItems(["Find from the data", "X", "Y"])
        self._sheet_axis.setToolTip("Image axis the light sheet travels along.")
        extra_row = QHBoxLayout()
        extra_row.addWidget(QLabel("Bead diameter"))
        extra_row.addWidget(self._bead_um)
        extra_row.addWidget(QLabel("Sheet travels along"))
        extra_row.addWidget(self._sheet_axis)
        extra_row.addStretch(1)
        form.addRow("", extra_row)
        root.addWidget(params_box)

        # --- Run ---
        run_row = QHBoxLayout()
        self._run_btn = QPushButton("Run PSF Analysis")
        self._run_btn.setStyleSheet("font-weight: bold; padding: 6px;")
        self._run_btn.clicked.connect(self._on_run)
        run_row.addWidget(self._run_btn)
        self._stop_btn = QPushButton("Stop")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        run_row.addWidget(self._stop_btn)
        self._status = QLabel("")
        self._status.setWordWrap(True)
        run_row.addWidget(self._status, stretch=1)
        root.addLayout(run_row)

        # --- Results ---
        tabs = QTabWidget()
        self._compare_table = QTableWidget(0, len(_COMPARE_COLUMNS))
        self._compare_table.setHorizontalHeaderLabels(_COMPARE_COLUMNS)
        self._compare_table.setToolTip(
            "Medians over accepted beads, in µm.\n"
            "FWHM X / Y: lateral width in the bead's brightest plane.\n"
            "X / Y at focus: lateral width in each axis's own sharpest plane.\n"
            "X-Y focus offset: Z of the sharpest X minus Z of the sharpest Y;\n"
            "not zero means astigmatism, and then the brightest-plane widths\n"
            "overstate the lateral PSF.\n"
            "Axial FWHM Z: the system PSF along Z (axial resolution), from the\n"
            "line through each bead's brightest voxel.\n"
            "Sheet thickness: FWHM of each bead's summed light against Z, the\n"
            "light-sheet thickness (1/e² thickness = 1.70 x this)."
        )
        tabs.addTab(self._compare_table, "Compare stacks")

        beads_page = QSplitter(Qt.Horizontal)
        self._bead_table = QTableWidget(0, len(_BEAD_COLUMNS))
        self._bead_table.setHorizontalHeaderLabels(_BEAD_COLUMNS)
        self._bead_table.itemSelectionChanged.connect(self._on_bead_selected)
        beads_page.addWidget(self._bead_table)
        self._fit_plot = _Plot("Select a bead to see its fits")
        beads_page.addWidget(self._fit_plot)
        beads_page.setSizes([560, 540])
        tabs.addTab(beads_page, "Beads")

        sheet_page = QWidget()
        sheet_layout = QVBoxLayout(sheet_page)
        self._sheet_text = QLabel("")
        self._sheet_text.setWordWrap(True)
        self._sheet_text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        sheet_layout.addWidget(self._sheet_text)
        self._sheet_plot = _Plot("Run an analysis to see the sheet across the field")
        sheet_layout.addWidget(self._sheet_plot, stretch=1)
        tabs.addTab(sheet_page, "Sheet across the field")
        split.addWidget(tabs)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([330, 430])

        actions = QHBoxLayout()
        actions.addStretch(1)
        self._export_btn = QPushButton("Export CSV…")
        self._export_btn.clicked.connect(self._on_export)
        self._export_btn.setEnabled(False)
        actions.addWidget(self._export_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        actions.addWidget(close_btn)
        outer.addLayout(actions)

    @staticmethod
    def _spin(lo, hi, decimals, suffix, special, tip, value=0.0):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(decimals)
        if special:
            w.setSpecialValueText(special)
        w.setValue(value)
        w.setSuffix(suffix)
        w.setToolTip(tip)
        return w

    # ------------------------------------------------------------------ inputs
    def _on_add_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, "Select acquisition folder", self._last_dir
        )
        if path:
            self._add_paths([path])

    def _on_add_images(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select bead images", self._last_dir, _IMAGE_FILTER
        )
        if paths:
            self._add_paths(paths)

    def _add_paths(self, paths):
        self._last_dir = str(Path(paths[0]).parent)
        try:
            new = inputs_from_paths(paths)
        except Exception as exc:
            QMessageBox.critical(self, "Could not open - PSF Analysis", str(exc))
            return
        self._stacks.extend(new)
        self._fill_stack_table()

    def _on_clear(self):
        self._stacks = []
        self._results = []
        self._fill_stack_table()

    def _fill_stack_table(self):
        t = self._stack_table
        t.blockSignals(True)
        t.setRowCount(len(self._stacks))
        for row, s in enumerate(self._stacks):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked)
            t.setItem(row, 0, check)
            t.setItem(row, 1, _cell(s.label))
            z, _, xy = s.voxel_um
            t.setItem(
                row,
                2,
                _cell(f"{z:.4g} µm" if z else "not recorded", s.sources.get("z")),
            )
            t.setItem(
                row,
                3,
                _cell(f"{xy:.4g} µm" if xy else "not recorded", s.sources.get("xy")),
            )
            t.setItem(row, 4, _cell("; ".join(s.warnings)))
        t.resizeColumnsToContents()
        t.blockSignals(False)
        self._update_run_enabled()

    def _checked_rows(self) -> List[int]:
        rows = []
        for r in range(self._stack_table.rowCount()):
            item = self._stack_table.item(r, 0)
            if item is not None and item.checkState() == Qt.Checked:
                rows.append(r)
        return rows

    def _voxel_for(self, stack: StackInput):
        """(z, y, x) for a stack, or None where nothing gives a value."""
        z_in, xy_in = self._z_um.value() or None, self._xy_um.value() or None
        if self._override_cb.isChecked():
            return (z_in, xy_in, xy_in)
        z, y, x = stack.voxel_um
        return (z or z_in, y or x or xy_in, x or xy_in)

    def _update_run_enabled(self, *_args):
        """Run needs a checked stack and a pixel size and Z step for each."""
        rows = self._checked_rows()
        missing = [
            self._stacks[r].label
            for r in rows
            if not all(self._voxel_for(self._stacks[r]))
        ]
        ready = bool(rows) and not missing
        self._run_btn.setEnabled(ready and not self._running)
        if not rows:
            self._run_btn.setToolTip("Add an acquisition folder or bead image first.")
        elif missing:
            self._run_btn.setToolTip(
                "Pixel size or Z step unknown for:\n"
                + "\n".join(missing[:8])
                + "\nEnter it under Voxel size."
            )
        else:
            self._run_btn.setToolTip("")

    # --------------------------------------------------------------------- run
    def _settings(self) -> PSFSettings:
        return PSFSettings(
            threshold_rel=float(self._threshold_rel.value()),
            min_distance_px=int(self._min_dist.value()),
            window_um=float(self._window_um.value()),
            axial_window_um=float(self._axial_um.value()),
            sheet_window_um=float(self._sheet_um.value()),
            min_separation_um=float(self._min_sep.value()),
            bead_diameter_um=float(self._bead_um.value()) or None,
        )

    def _on_run(self):
        rows = self._checked_rows()
        if not rows:
            return
        stacks = [self._stacks[r] for r in rows]
        overrides = []
        for s in stacks:
            v = self._voxel_for(s)
            overrides.append(
                v if (self._override_cb.isChecked() or v != tuple(s.voxel_um)) else None
            )
        self._run_stacks = stacks
        self._results = [None] * len(stacks)
        self._errors = {}
        self._running = True
        self._run_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._export_btn.setEnabled(False)
        self.setCursor(Qt.BusyCursor)
        self._worker = _AnalysisWorker(stacks, overrides, self._settings(), parent=self)
        self._worker.progress.connect(
            lambda i, n, label: self._status.setText(
                f"Analyzing {i + 1} of {n}: {label}"
            )
        )
        self._worker.stack_done.connect(self._on_stack_done)
        self._worker.stack_failed.connect(self._on_stack_failed)
        self._worker.all_done.connect(self._on_all_done)
        self._worker.start()

    def _on_stop(self):
        if self._worker is not None:
            self._worker.stop()
            self._status.setText("Stopping after the current stack…")

    def _on_stack_done(self, index, result):
        self._results[index] = result
        self._fill_results()

    def _on_stack_failed(self, index, message):
        self._errors[index] = message
        self._fill_results()

    def _on_all_done(self):
        self._running = False
        self._stop_btn.setEnabled(False)
        self.unsetCursor()
        self._update_run_enabled()
        done = [r for r in self._results if r is not None]
        self._export_btn.setEnabled(bool(done))
        self._status.setText(
            f"Analyzed {len(done)} of {len(self._run_stacks)} stacks"
            + (
                f"; {len(self._errors)} failed (see Compare stacks)"
                if self._errors
                else "."
            )
        )
        self._fill_sheet()

    # ----------------------------------------------------------------- results
    def _fill_results(self):
        stacks = getattr(self, "_run_stacks", [])
        t = self._compare_table
        t.setRowCount(len(stacks))
        for i, s in enumerate(stacks):
            r = self._results[i]
            t.setItem(i, 0, _cell(s.label))
            if r is None:
                err = self._errors.get(i)
                t.setItem(i, 1, _cell("failed" if err else "…"))
                for c in range(2, len(_COMPARE_COLUMNS) - 1):
                    t.setItem(i, c, _cell(""))
                t.setItem(i, len(_COMPARE_COLUMNS) - 1, _cell(err or ""))
                continue
            m = r.summary()
            t.setItem(i, 1, _cell(f"{r.n_accepted} of {r.n_detected}"))
            for c, key in enumerate(_COMPARE_KEYS, start=2):
                text = _fmt(m[f"{key}_median"])
                if m[f"{key}_median"] is not None:
                    text += f" ± {_fmt(m[f'{key}_std'])}"
                corrected = m.get(f"{key}_median_bead_corrected")
                tip = (
                    f"Bead-corrected median: {_fmt(corrected, 3)} µm"
                    if corrected
                    else None
                )
                t.setItem(i, c, _cell(text, tip))
            src = f"Z: {r.sources.get('z')}; XY: {r.sources.get('xy')}"
            last = len(_COMPARE_COLUMNS) - 1
            t.setItem(i, last - 1, _cell(src, src))
            t.setItem(i, last, _cell("; ".join(r.warnings), "\n".join(r.warnings)))
        t.resizeColumnsToContents()

        rows = [
            (i, b)
            for i, r in enumerate(self._results)
            if r is not None
            for b in r.beads
        ]
        self._bead_rows = rows
        bt = self._bead_table
        bt.setRowCount(len(rows))
        for row, (i, b) in enumerate(rows):
            r2x = b.fits["x"].r_squared if "x" in b.fits else None
            if b.accepted:
                status = (
                    "; ".join(
                        [f for f in [b.sheet_flag and f"sheet: {b.sheet_flag}"] if f]
                        + b.notes
                    )
                    or "accepted"
                )
            else:
                status = b.reject_reason or "rejected"
            sheet = b.sheet.fwhm_um if b.sheet is not None else None
            values = [
                stacks[i].label,
                str(b.bead_id),
                _fmt(b.fwhm_x_um),
                _fmt(b.fwhm_y_um),
                _fmt(b.focus_fwhm_x_um),
                _fmt(b.focus_fwhm_y_um),
                _fmt(b.astigmatism_um),
                _fmt(b.fwhm_z_um),
                _fmt(sheet),
                _fmt(r2x, 3),
                status,
            ]
            for c, v in enumerate(values):
                bt.setItem(row, c, _cell(v))
        bt.resizeColumnsToContents()

    def _on_bead_selected(self):
        sel = self._bead_table.selectionModel().selectedRows()
        if not sel or not getattr(self, "_bead_rows", None):
            return
        i, bead = self._bead_rows[sel[0].row()]
        self._fit_plot.show_bead(bead)

    def _fill_sheet(self):
        stacks = getattr(self, "_run_stacks", [])
        axis = {1: "x", 2: "y"}.get(self._sheet_axis.currentIndex())
        profiles = sheet_profiles(stacks, self._results, axis=axis)
        lines = []
        series = []
        for group, prof in profiles.items():
            if prof is None:
                lines.append(
                    f"<b>{group}</b>: fewer than 6 beads with a usable sheet measurement."
                )
                continue
            lines.append(f"<b>{group}</b>: {prof.describe()}")
            rs = [
                r
                for s, r in zip(stacks, self._results)
                if r is not None and s.group == group
            ]
            pts = sheet_points(rs)
            col = 0 if prof.axis == "x" else 1
            series.append((group, prof, [p[col] for p in pts], [p[2] for p in pts]))
        lines.append(
            "Thickness is the FWHM of each bead's summed light against Z; the 1/e² "
            "thickness (2 w0) is 1.70 times it. Sheet length = 2 x Rayleigh range. "
            "With an axially swept sheet (ASLM) this is the effective sheet."
        )
        self._sheet_text.setText("<br>".join(lines))
        self._sheet_plot.show_sheet(series)

    # ------------------------------------------------------------------ export
    def _on_export(self):
        done = [r for r in self._results if r is not None]
        if not done:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export PSF results",
            str(Path(self._last_dir) / "psf_results.csv"),
            "CSV (*.csv)",
        )
        if not path:
            return
        try:
            write_csv(done, path)
        except Exception as exc:
            QMessageBox.critical(self, "Export failed - PSF Analysis", str(exc))
            return
        self._status.setText(f"Wrote {path}")

    def closeEvent(self, event):
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            self._worker.wait(10000)
        super().closeEvent(event)


_COMPARE_COLUMNS = [
    "Stack",
    "Beads",
    "FWHM X",
    "FWHM Y",
    "X at focus",
    "Y at focus",
    "X-Y focus offset",
    "Axial FWHM Z",
    "Sheet thickness",
    "Voxel size source",
    "Cautions",
]
_COMPARE_KEYS = (
    "fwhm_x_um",
    "fwhm_y_um",
    "focus_fwhm_x_um",
    "focus_fwhm_y_um",
    "astigmatism_um",
    "fwhm_z_um",
    "sheet_fwhm_um",
)
_BEAD_COLUMNS = [
    "Stack",
    "#",
    "FWHM X",
    "FWHM Y",
    "X at focus",
    "Y at focus",
    "X-Y focus offset",
    "Axial Z",
    "Sheet",
    "R²(x)",
    "Status",
]


def _cell(text, tip=None) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
    if tip:
        item.setToolTip(tip)
    return item


class _Plot(QWidget):
    """Embedded matplotlib canvas for a bead's fits or the sheet profile."""

    def __init__(self, placeholder: str, parent=None):
        super().__init__(parent)
        import matplotlib

        matplotlib.use("QtAgg", force=False)
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self._placeholder = placeholder
        self._figure = Figure(figsize=(5, 4), tight_layout=True)
        self._canvas = FigureCanvasQTAgg(self._figure)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._canvas)
        self._draw_placeholder()

    def _draw_placeholder(self):
        self._figure.clear()
        ax = self._figure.add_subplot(111)
        ax.text(
            0.5,
            0.5,
            self._placeholder,
            ha="center",
            va="center",
            transform=ax.transAxes,
            color="gray",
        )
        ax.set_axis_off()
        self._canvas.draw_idle()

    def show_bead(self, bead):
        panels = [(a.upper(), bead.fits[a]) for a in ("x", "y", "z") if a in bead.fits]
        if bead.sheet is not None:
            panels.append(("Sheet (summed light)", bead.sheet))
        if not panels:
            self._draw_placeholder()
            return
        self._figure.clear()
        for i, (name, fit) in enumerate(panels):
            ax = self._figure.add_subplot(len(panels), 1, i + 1)
            if fit.coords_px is not None and fit.profile is not None:
                um = fit.fwhm_um / fit.fwhm_px if fit.fwhm_px else 1.0
                x = (fit.coords_px - fit.mu_px) * um
                ax.plot(x, fit.profile, "o", ms=3, label="data")
                ax.plot(x, fit.fit_curve, "-", label="fit")
            ax.set_title(
                f"{name}  FWHM {fit.fwhm_um:.2f} µm  R² {fit.r_squared:.3f}", fontsize=9
            )
            ax.tick_params(labelsize=7)
        self._figure.axes[-1].set_xlabel(
            "distance from the fitted center (µm)", fontsize=8
        )
        self._figure.suptitle(f"Bead #{bead.bead_id}", fontsize=10)
        self._canvas.draw_idle()

    def show_sheet(self, series):
        if not series:
            self._draw_placeholder()
            return
        import numpy as np

        from py2flamingo.psf_analysis.sheet import thickness_model

        self._figure.clear()
        ax = self._figure.add_subplot(111)
        markers = ["o", "s", "^", "D"]
        for k, (group, prof, pos, fwhm) in enumerate(series):
            line = ax.plot(pos, fwhm, markers[k % 4], ms=4, alpha=0.7, label=group)[0]
            if not prof.flat:
                grid = np.linspace(min(pos), max(pos), 200)
                ax.plot(
                    grid,
                    thickness_model(
                        grid,
                        prof.waist_fwhm_um,
                        prof.waist_position_um,
                        prof.rayleigh_range_um,
                    ),
                    "-",
                    color=line.get_color(),
                )
        ax.set_xlabel(
            f"position along {series[0][1].axis.upper()} in the camera frame (µm)"
        )
        ax.set_ylabel("sheet thickness, FWHM (µm)")
        ax.set_ylim(bottom=0)
        ax.legend(fontsize=8)
        self._canvas.draw_idle()
