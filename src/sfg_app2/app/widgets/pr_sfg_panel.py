from __future__ import annotations
import logging

from matplotlib.pyplot import step
import numpy as np
from PySide6.QtCore import Signal, Qt, QTimer
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QRadioButton, QButtonGroup,
    QComboBox, QCheckBox, QSpinBox, QDoubleSpinBox,
    QFrame, QSizePolicy,
    QTableWidget, QTableWidgetItem, QHeaderView,
)

from sfg_app2.app.widgets.spectrum_plot_widget import SpectrumPlotWidget
from sfg_app2.app.widgets.dockable_panels import DockablePlotPanel
from sfg_app2.app.widgets.frame_exclude_widget import FrameCheckStrip
from sfg_app2.app.utils.loading_indicator import show_loading
from sfg_app2.app.utils.phase_wrap import wrap_phase_for_plot
from sfg_app2.processing.baseline import fit_offset_from_markers, _resolve_offset
from sfg_app2.processing.smoothing import smooth
from sfg_app2.app.widgets.smoothing_editor import BackgroundSmoothingEditor
from sfg_app2.app.widgets.window_params_editor import WindowParamsEditor
from sfg_app2.processing.pr_sfg.config import PRSFGConfig
from sfg_app2.processing.pr_sfg.windows import WINDOW_TYPE_NAMES

logger = logging.getLogger(__name__)

PR_STEPS = [
    "raw", "despiked", "averaged",
    "bg_smooth", "fft_filter", "ifft", "normalization",
]
PR_STEP_LABELS = {
    "raw":           "Raw",
    "despiked":      "Despiked",
    "averaged":      "Averaged",
    "bg_smooth":     "BG Sub + Window",
    "fft_filter":    "FFT + Filter",
    "ifft":          "iFFT",
    "normalization": "Normalization",
}
TIME_DOMAIN_STEPS = {"fft_filter"}

# which param section opens automatically per step
STEP_SECTION = {
    "raw":           None,
    "despiked":      "despike",
    "averaged":      None,
    "bg_smooth":     "bg_smooth",
    "fft_filter":    "fft_window",
    "ifft":          None,
    "normalization": "normalization",
}

# steps that support sample/ref/both selector
COMPONENT_STEPS = {
    "raw", "despiked", "averaged",
    "bg_smooth", "fft_filter", "ifft",
}


class PRSFGPanel(QWidget, DockablePlotPanel):
    """Right panel for phase-resolved sets in the Process/Review tab."""

    processing_complete = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)

        self._matched_set  = None
        self._matched_index: int = -1

        # per-step cache — keyed by matched_set_index
        # each entry: dict with keys matching PR_STEPS
        self._cache: dict[int, dict] = {}
        self._exclude_frames: dict[int, dict[str, set]] = {}
        self._last_step: str | None = None
        self._norm_lines: dict = {}
        self._norm_ax2 = None

        # background-offset markers — global (x, y) values, see
        # _build_bg_smooth_section()'s docstring
        self._bg_markers: list[tuple[float, float]] = []
        self._marker_just_picked = False

        # debounce timer for rapid signal firing
        self._redraw_timer = QTimer()
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(50)          # ms — tune if needed
        self._redraw_timer.timeout.connect(self._refresh_plot)


        self._auto_process_timer = QTimer()
        self._auto_process_timer.setSingleShot(True)
        self._auto_process_timer.setInterval(400)   # 400ms — feels responsive but not jumpy
        self._auto_process_timer.timeout.connect(self._do_auto_process)
        self._auto_process_step: str | None = None

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(4)

        # ── Row 1: step selector ──────────────────────────────────────────────
        main_layout.addWidget(self._build_step_selector())

        # ── Row 2: component + apply row (hidden when not applicable) ─────────
        self._component_row = self._build_component_row()
        main_layout.addWidget(self._component_row)

        # ── Row 3: plot area, with parameter sections as docks around it —
        # fft_window no longer needs the old "beside the plot" special case
        # (it could run to 7 fields and got cramped stacked vertically with
        # everything else) since a dock can be freely resized/floated.
        self.plot_widget = SpectrumPlotWidget()
        self.plot_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.plot_widget.canvas.mpl_connect('button_press_event', self._on_plot_click)
        self.plot_widget.canvas.mpl_connect('pick_event', self._on_marker_pick)

        self._init_dock_area(self.plot_widget)
        self._add_dock("despike", "Despike parameters", self._build_despike_section())
        self._add_dock("exclude_frames", "Exclude frames", self._build_exclude_frames_section(),
                        expand_horizontally=True)
        self._add_dock("bg_smooth", "Background subtraction + window", self._build_bg_smooth_section())
        self._add_dock("fft_window", "FFT filter window parameters", self._build_fft_window_section())
        self._add_dock("normalization", "Normalization parameters", self._build_normalization_section())
        main_layout.addWidget(self._dock_main_window)

        self._connect_signals()
        self._on_step_changed()

    # ── Step selector ─────────────────────────────────────────────────────────

    def _build_step_selector(self) -> QFrame:
        frame = QFrame()
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        frame.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.addWidget(QLabel("Step:"))

        self._step_group  = QButtonGroup(self)
        self._step_radios: dict[str, QRadioButton] = {}
        for step in PR_STEPS:
            rb = QRadioButton(PR_STEP_LABELS[step])
            rb.setEnabled(step == "raw")
            self._step_radios[step] = rb
            self._step_group.addButton(rb)
            layout.addWidget(rb)

        self._step_radios["raw"].setChecked(True)
        return frame

    # ── Component + apply row ─────────────────────────────────────────────────

    def _build_component_row(self) -> QFrame:
        frame = QFrame()
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(4, 0, 4, 0)

        self._pair_label = QLabel("Pair:")
        self._pair_combo = QComboBox()
        self._pair_combo.addItems(["Sample pair", "Reference pair", "Both pairs"])
        self._pair_combo.setFixedWidth(120)
        self._pair_combo.setToolTip("Select which pair(s) to show in the plot")
        self._pair_combo.setCurrentIndex(2)   # default to both pairs

        self._source_label = QLabel("Show:")
        self._source_combo = QComboBox()
        self._source_combo.addItems(["Signal", "Background", "Both"])
        self._source_combo.setFixedWidth(110)
        self._source_combo.setToolTip("Select which component(s) to show in the plot")
        self._source_combo.setCurrentIndex(2)   # default to both

        self._view_label = QLabel("View:")
        self._view_combo = QComboBox()
        self._view_combo.addItems(["Signal + Background", "Subtracted result"])
        self._view_combo.setFixedWidth(170)
        self._view_combo.setToolTip("Select which view to show in the plot")

        for w in [self._pair_label, self._pair_combo,
                self._source_label, self._source_combo,
                self._view_label, self._view_combo]:
            layout.addWidget(w)

        layout.addStretch()

        self._legend_label = QLabel("Legend:")
        self._legend_combo = QComboBox()
        self._legend_combo.addItems(["No legend", "Minimized legend", "Full legend"])
        self._legend_combo.setCurrentIndex(1)
        self._legend_combo.setToolTip(
            "Minimized legend shows one entry per component (the frames of "
            "Raw/Despiked collapse into one); Full legend lists every curve"
        )
        layout.addWidget(self._legend_label)
        layout.addWidget(self._legend_combo)

        self._process_btn = QPushButton("▶ Process all")
        self._process_btn.setToolTip("Run full pipeline from scratch")
        self._process_btn.setFixedWidth(110)
        layout.addWidget(self._process_btn)

        self._finish_btn = QPushButton("✓ Send to Spectra Library")
        self._finish_btn.setVisible(False)
        layout.addWidget(self._finish_btn)

        return frame

    # ── Param section builders ────────────────────────────────────────────────

    def _build_despike_section(self) -> QWidget:
        from PySide6.QtWidgets import QGridLayout
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)

        self._show_spikes_checkbox = QCheckBox("Show flagged spikes")
        self._show_spikes_checkbox.setToolTip(
            "Overlay the points currently being flagged as cosmic-ray spikes "
            "(at their original raw values) on the plot, for the Raw and "
            "Despiked steps."
        )
        outer.addWidget(self._show_spikes_checkbox)

        grid_widget = QWidget()
        grid = QGridLayout(grid_widget)
        grid.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(grid_widget)

        # headers
        grid.addWidget(QLabel(""), 0, 0)
        grid.addWidget(QLabel("Window"), 0, 1)
        grid.addWidget(QLabel("Threshold"), 0, 2)

        # Sample/Reference are real spectra; their backgrounds are flatter,
        # noisier dark-count traces that want a much wider smoothing window
        # and a looser threshold.
        _background_keys = {"background", "ref_background"}

        self._despike_params: dict[str, dict] = {}
        for row_idx, (key, label) in enumerate([
            ("signal",       "Sample"),
            ("background",   "Sample BG"),
            ("reference",    "Reference"),
            ("ref_background","Ref BG"),
        ], start=1):
            grid.addWidget(QLabel(label + ":"), row_idx, 0)
            default_window, default_threshold = (
                (300, 10.0) if key in _background_keys else (50, 20.0)
            )

            window_sb = QSpinBox()
            window_sb.setRange(3, 1001)
            window_sb.setSingleStep(10)
            window_sb.setValue(default_window)
            grid.addWidget(window_sb, row_idx, 1)

            threshold_sb = QDoubleSpinBox()
            threshold_sb.setRange(0.5, 10000.0)
            threshold_sb.setSingleStep(1.0)
            threshold_sb.setDecimals(1)
            threshold_sb.setValue(default_threshold)
            grid.addWidget(threshold_sb, row_idx, 2)

            self._despike_params[key] = {
                "window":    window_sb,
                "threshold": threshold_sb,
            }

        return w


    def _get_despike_params(self, key: str):
        from sfg_app2.processing.pr_sfg.steps import DeSpikeParams
        p = self._despike_params[key]
        return DeSpikeParams(
            window=p["window"].value(),
            threshold=p["threshold"].value(),
        )

    def _build_exclude_frames_section(self) -> QWidget:
        from PySide6.QtWidgets import QGridLayout
        w = QWidget()
        grid = QGridLayout(w)

        self._exclude_strips: dict[str, FrameCheckStrip] = {}
        for row_idx, (key, label) in enumerate([
            ("signal",        "Sample"),
            ("background",    "Sample BG"),
            ("reference",     "Reference"),
            ("ref_background","Ref BG"),
        ]):
            grid.addWidget(QLabel(label + ":"), row_idx, 0)
            strip = FrameCheckStrip()
            self._exclude_strips[key] = strip
            grid.addWidget(strip, row_idx, 1)

        return w

    def _get_exclude_frames(self, idx: int, component: str) -> set:
        return self._exclude_frames.get(idx, {}).get(component, set())

    def _set_exclude_frames(self, idx: int, component: str, frames: set):
        if idx not in self._exclude_frames:
            self._exclude_frames[idx] = {}
        self._exclude_frames[idx][component] = set(frames)

    def _on_exclude_frames_changed(self, component: str):
        if self._matched_index < 0:
            return
        excluded = self._exclude_strips[component].excluded_frames()
        self._set_exclude_frames(self._matched_index, component, excluded)

        c = self._cache.get(self._matched_index, {})
        for step in ("averaged", "bg_smooth", "fft_filter", "ifft", "normalization"):
            c.pop(step, None)

        self._auto_process_from("averaged")

    # ── Background offset markers ────────────────────────────────────────────

    def _reload_bg_marker_table(self):
        self._bg_marker_table.blockSignals(True)
        self._bg_marker_table.setRowCount(len(self._bg_markers))
        for row, (x, y) in enumerate(self._bg_markers):
            self._bg_marker_table.setItem(row, 0, QTableWidgetItem(f"{x:.6g}"))
            self._bg_marker_table.setItem(row, 1, QTableWidgetItem(f"{y:.6g}"))
        self._bg_marker_table.blockSignals(False)

    def _add_bg_marker(self, x: float, y: float):
        self._bg_markers.append((float(x), float(y)))
        self._reload_bg_marker_table()
        self._auto_process_from("bg_smooth")

    def _remove_bg_marker(self, index: int):
        if 0 <= index < len(self._bg_markers):
            del self._bg_markers[index]
        self._reload_bg_marker_table()
        self._auto_process_from("bg_smooth")

    def _on_add_bg_marker_row(self):
        self._add_bg_marker(0.0, 0.0)

    def _on_remove_bg_marker_row(self):
        row = self._bg_marker_table.currentRow()
        if row >= 0:
            self._remove_bg_marker(row)

    def _on_clear_bg_markers(self):
        self._bg_markers.clear()
        self._reload_bg_marker_table()
        self._auto_process_from("bg_smooth")

    def _on_bg_marker_cell_changed(self, row: int, col: int):
        if row >= len(self._bg_markers):
            return
        item = self._bg_marker_table.item(row, col)
        try:
            val = float(item.text()) if item is not None else None
        except ValueError:
            val = None
        if val is None:
            self._reload_bg_marker_table()   # revert invalid text
            return
        x, y = self._bg_markers[row]
        self._bg_markers[row] = (val, y) if col == 0 else (x, val)
        self._auto_process_from("bg_smooth")

    def _on_marker_pick(self, event):
        if not getattr(event.artist, "_is_bg_marker", False):
            return
        if not len(event.ind):
            return
        self._marker_just_picked = True
        self._remove_bg_marker(event.ind[0])

    def _on_plot_click(self, event):
        if self._marker_just_picked:
            self._marker_just_picked = False
            return
        if event.inaxes != self.plot_widget.ax:
            return
        if (self._current_step() != "bg_smooth"
                or self._view_combo.currentText() != "Signal + Background"):
            return
        if event.xdata is None or event.ydata is None:
            return
        self._add_bg_marker(event.xdata, event.ydata)

    def _plot_bg_markers(self):
        if not self._bg_markers:
            return
        xs = [m[0] for m in self._bg_markers]
        ys = [m[1] for m in self._bg_markers]
        line, = self.plot_widget.ax.plot(
            xs, ys, marker="o", linestyle="none",
            markersize=8, markerfacecolor="black",
            markeredgecolor="white", markeredgewidth=1,
            picker=5, zorder=6, label="_nolegend_",
        )
        line._is_bg_marker = True

    def _fit_bg_offset(self, averaged):
        """averaged: pr_sfg.steps.AveragedData — its bg_avg/wavelength
        (nm, markers are placed on the nm plot) are the curve the markers'
        residuals are fit against."""
        if not self._bg_markers:
            return None
        degree = self._bg_offset_degree.value()
        # Against the smoothed background, i.e. the one actually subtracted.
        return fit_offset_from_markers(
            self._bg_markers, degree,
            averaged.wavelength, smooth(averaged.bg_avg, self._bg_smoothing_editor.spec("sample")),
        )

    def _build_bg_smooth_section(self) -> QWidget:
        """The offset added to the averaged signal background before
        subtraction. Fit (least-squares, degree set by style) through
        markers placed by clicking the plot in the "Signal + Background"
        view, or editing the table — same marker-driven approach as
        ConventionalPanel's background correction (see its
        _build_bg_offset_section() docstring for the "markers are global
        values" reasoning, which applies here too). Unlike the conventional panel's
        background correction, this one has no separate "apply" toggle —
        confirmed nothing reads a checked-state for this section, it was
        purely the old groupbox's collapse/expand cosmetic.
        """
        w = QWidget()
        layout = QVBoxLayout(w)

        style_row = QHBoxLayout()
        style_row.addWidget(QLabel("BG offset degree:"))
        self._bg_offset_degree = QSpinBox()
        self._bg_offset_degree.setRange(0, 6)
        self._bg_offset_degree.setValue(0)
        self._bg_offset_degree.setToolTip("0 = constant, 1 = linear, 2+ = polynomial")
        style_row.addWidget(self._bg_offset_degree)
        style_row.addStretch()
        layout.addLayout(style_row)

        marker_label = QLabel(
            "Markers (click the plot in \"Signal + Background\" view to add, "
            "click a marker to remove, or edit here):"
        )
        marker_label.setWordWrap(True)
        marker_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(marker_label)
        self._bg_marker_table = QTableWidget(0, 2)
        self._bg_marker_table.setHorizontalHeaderLabels(["X", "Y"])
        self._bg_marker_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._bg_marker_table.verticalHeader().setVisible(False)
        self._bg_marker_table.setMaximumHeight(120)
        layout.addWidget(self._bg_marker_table)

        marker_btn_row = QHBoxLayout()
        self._add_bg_marker_btn = QPushButton("Add row")
        self._remove_bg_marker_btn = QPushButton("Remove selected")
        self._clear_bg_marker_btn = QPushButton("Clear all")
        marker_btn_row.addWidget(self._add_bg_marker_btn)
        marker_btn_row.addWidget(self._remove_bg_marker_btn)
        marker_btn_row.addWidget(self._clear_bg_marker_btn)
        marker_btn_row.addStretch()
        layout.addLayout(marker_btn_row)

        self._bg_smoothing_editor = BackgroundSmoothingEditor()
        layout.addWidget(self._bg_smoothing_editor)

        window_label = QLabel(
            "Window — applied after the subtracted data is converted to "
            "the uniform wavenumber grid (values snap to the nearest point):"
        )
        window_label.setWordWrap(True)
        window_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(window_label)
        self._pre_window_editor = WindowParamsEditor(
            "nm", PRSFGConfig().pre_window, allow_edge_default=True,
        )
        layout.addWidget(self._pre_window_editor)

        return w

    def _build_fft_window_section(self) -> QWidget:
        """FFT mask geometry in ps on the FFT time axis (0 = zero delay),
        snapped to the nearest time bin by the pipeline."""
        w = QWidget()
        outer = QVBoxLayout(w)
        self._fft_window_editor = WindowParamsEditor("ps", PRSFGConfig().fft_window)
        outer.addWidget(self._fft_window_editor)
        outer.addStretch()
        return w

    def _build_normalization_section(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)

        # exposure + phase row
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("Sample exp (s):"))
        self._sample_exp = QDoubleSpinBox()
        self._sample_exp.setRange(0.001, 100000.0)
        self._sample_exp.setValue(300.0)
        row1.addWidget(self._sample_exp)
        row1.addWidget(QLabel("Ref exp (s):"))
        self._ref_exp = QDoubleSpinBox()
        self._ref_exp.setRange(0.001, 100000.0)
        self._ref_exp.setValue(30.0)
        row1.addWidget(self._ref_exp)
        row1.addWidget(QLabel("Phase corr (°):"))
        self._phase_corr = QDoubleSpinBox()
        self._phase_corr.setRange(-360.0, 360.0)
        self._phase_corr.setSingleStep(2.0)
        self._phase_corr.setValue(0.0)
        row1.addWidget(self._phase_corr)
        row1.addStretch()
        layout.addLayout(row1)

        # component checkboxes row
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Plot:"))
        self._cb_imag     = QCheckBox("Im(χ⁽²⁾)")
        self._cb_real     = QCheckBox("Re(χ⁽²⁾)")
        self._cb_abs2 = QCheckBox("|χ⁽²⁾|²")
        self._cb_phase    = QCheckBox("Phase")
        self._cb_errors   = QCheckBox("Show errors")
        self._cb_imag.setChecked(True)
        self._cb_real.setChecked(True)
        for cb in [self._cb_imag, self._cb_real,
                   self._cb_abs2, self._cb_phase, self._cb_errors]:
            row2.addWidget(cb)

        row2.addWidget(QLabel("Phase range:"))
        self._phase_range_combo = QComboBox()
        self._phase_range_combo.addItem("[-180°, 180°]", userData="pm180")
        self._phase_range_combo.addItem("[0°, 360°)", userData="0to360")
        row2.addWidget(self._phase_range_combo)

        row2.addStretch()
        layout.addLayout(row2)

        return w

    # ── Signal wiring ─────────────────────────────────────────────────────────

    def _connect_signals(self):
        # step selector
        for rb in self._step_radios.values():
            rb.toggled.connect(
                lambda checked, r=rb: self._on_step_changed() if checked else None
            )

        # view combos — just replot, no reprocess needed
        for widget in [self._pair_combo, self._source_combo, self._view_combo,
                       self._legend_combo]:
            widget.currentIndexChanged.connect(self._redraw_timer.start)

        # normalization checkboxes — just replot
        for cb in [self._cb_imag, self._cb_real,
                self._cb_abs2, self._cb_phase, self._cb_errors]:
            cb.stateChanged.connect(self._redraw_timer.start)
        self._phase_range_combo.currentIndexChanged.connect(self._redraw_timer.start)

        self._show_spikes_checkbox.toggled.connect(self._redraw_timer.start)

        # despike params → auto-reprocess from despike step
        for key in self._despike_params:
            self._despike_params[key]["window"].valueChanged.connect(
                lambda: self._auto_process_from("despiked")
            )
            self._despike_params[key]["threshold"].valueChanged.connect(
                lambda: self._auto_process_from("despiked")
            )

        # frame exclusion → auto-reprocess from averaged step
        for key in self._exclude_strips:
            self._exclude_strips[key].changed.connect(
                lambda k=key: self._on_exclude_frames_changed(k)
            )

        # bg subtraction params → auto-reprocess from bg_smooth step
        self._pre_window_editor.changed.connect(lambda: self._auto_process_from("bg_smooth"))
        self._bg_offset_degree.valueChanged.connect(
            lambda: self._auto_process_from("bg_smooth")
        )
        self._bg_smoothing_editor.changed.connect(lambda: self._auto_process_from("bg_smooth"))
        self._add_bg_marker_btn.clicked.connect(self._on_add_bg_marker_row)
        self._remove_bg_marker_btn.clicked.connect(self._on_remove_bg_marker_row)
        self._clear_bg_marker_btn.clicked.connect(self._on_clear_bg_markers)
        self._bg_marker_table.cellChanged.connect(self._on_bg_marker_cell_changed)

        # FFT params → auto-reprocess from fft_filter step
        self._fft_window_editor.changed.connect(lambda: self._auto_process_from("fft_filter"))

        # normalization params → auto-reprocess from normalization step
        for sb in [self._sample_exp, self._ref_exp, self._phase_corr]:
            sb.valueChanged.connect(lambda: self._auto_process_from("normalization"))

        self._finish_btn.clicked.connect(self._on_finish)
        self._process_btn.clicked.connect(self._on_process)

    # ── Step change ───────────────────────────────────────────────────────────

    def _on_step_changed(self):
        step = self._current_step()

        # One Pair selector for every step that has a sample and a
        # reference side, so the choice carries from step to step.
        pair_steps   = {"raw", "despiked", "averaged", "bg_smooth", "fft_filter", "ifft"}
        source_steps = {"raw", "despiked", "averaged"}
        view_steps   = {"bg_smooth"}

        self._pair_label.setVisible(step in pair_steps)
        self._pair_combo.setVisible(step in pair_steps)
        self._source_label.setVisible(step in source_steps)
        self._source_combo.setVisible(step in source_steps)
        self._view_label.setVisible(step in view_steps)
        self._view_combo.setVisible(step in view_steps)

        self._component_row.setVisible(True)
        self._process_btn.setVisible(step != "normalization")
        self._finish_btn.setVisible(step == "normalization")

        section_key = STEP_SECTION.get(step)
        visible = {section_key} if section_key else set()
        if step in ("raw", "despiked", "averaged"):
            visible.add("exclude_frames")
        self._set_dock_visibility(visible, focus_key=section_key)

        self._refresh_plot()

    def _on_finish(self):
        c = self._cache.get(self._matched_index, {})
        if "normalization" in c and self._matched_set:
            self.processing_complete.emit(
                {self._matched_set.signal.path.name: c["normalization"]}
            )

    # ── Plot ──────────────────────────────────────────────────────────────────

    def _refresh_plot(self):
        step = self._current_step()
        step_changed = step != self._last_step
        self._last_step = step

        cache = self._cache.get(self._matched_index, {})

        # normalization with existing lines — skip all clearing, update in place
        if step == "normalization" and self._norm_lines and not step_changed:
            if "normalization" in cache:
                try:
                    self._plot_normalization(cache["normalization"])
                except Exception as e:
                    logger.warning("Normalization plot failed: %s", e, exc_info=True)
            self._apply_legend()
            if self._cb_phase.isChecked():
                self.plot_widget.figure.tight_layout(rect=[0, 0, 1, 1])
            else:
                self.plot_widget.figure.tight_layout()
            self.plot_widget.canvas.draw_idle()
            return

        if step_changed:
            self.plot_widget.full_clear()
            self._norm_lines.clear()
            self._norm_ax2 = None
        else:
            self.plot_widget.soft_clear()

        if step == "raw":
            self._plot_raw()
            self._apply_legend()
            self.plot_widget.sync_x_range()
            self.plot_widget.canvas.draw_idle()
            return

        if step not in cache:
            if step in {"despiked", "averaged"}:
                self._plot_raw()
                self.plot_widget.ax.set_title(
                    f"{PR_STEP_LABELS[step]} — showing raw data. "
                    f"Adjust parameters — changes apply automatically."
                )
            else:
                self.plot_widget.set_labels(
                    title=f"{PR_STEP_LABELS[step]} — adjust parameters to compute"
                )
            self._apply_legend()
            self.plot_widget.sync_x_range()
            self.plot_widget.canvas.draw_idle()
            return

        try:
            plotter = {
                "despiked":      self._plot_despiked,
                "averaged":      self._plot_averaged,
                "bg_smooth":     self._plot_bg_smooth,
                "fft_filter":    self._plot_fft_filter,
                "ifft":          self._plot_ifft,
                "normalization": self._plot_normalization,
            }.get(step)
            if plotter:
                plotter(cache[step])
        except Exception as e:
            logger.warning("PR-SFG plot failed at '%s': %s", step, e, exc_info=True)
        self._apply_legend()

        if step_changed:
            self.plot_widget.sync_x_range()
        else:
            self.plot_widget._apply_x_range()

        self.plot_widget.figure.tight_layout()
        self.plot_widget.canvas.draw_idle()

    def _apply_legend(self):
        """One legend for whatever the current step drew, per the Legend
        combo. Lines are gathered from every axes in the figure, so curves
        on a twinx() overlay (window, FFT mask, phase) are included; hidden
        lines, lines on a hidden axes, and "_"-labelled ones are skipped.
        Minimized collapses lines sharing a `_legend_group` (the per-frame
        curves of Raw/Despiked) into one entry per component."""
        ax = self.plot_widget.ax
        old = ax.get_legend()
        if old is not None:
            old.remove()

        mode = self._legend_combo.currentText()
        if mode == "No legend":
            return

        lines = [
            line
            for a in self.plot_widget.figure.axes if a.get_visible()
            for line in a.get_lines()
            if line.get_visible() and line.get_label()
            and not line.get_label().startswith("_")
        ]
        if not lines:
            return

        if mode == "Full legend":
            ax.legend(lines, [l.get_label() for l in lines], fontsize=8)
            return

        import matplotlib.colors as mcolors
        import matplotlib.lines as mlines
        groups: dict[object, list] = {}
        for line in lines:
            groups.setdefault(getattr(line, "_legend_group", None) or line, []).append(line)

        handles, labels = [], []
        for key, members in groups.items():
            if len(members) == 1:
                handles.append(members[0])
                labels.append(members[0].get_label() if not isinstance(key, str) else key)
                continue
            colors = {mcolors.to_hex(m.get_color()) for m in members}
            first = members[0]
            handles.append(mlines.Line2D(
                [], [],
                color=first.get_color() if len(colors) == 1 else "gray",
                linestyle=first.get_linestyle(), linewidth=first.get_linewidth(),
                marker=first.get_marker(),
            ))
            labels.append(f"{key} ({len(members)} frames)")
        ax.legend(handles, labels, fontsize=8)

    def _component(self) -> str:
        """'sample' / 'reference' / 'both', from the Pair combo."""
        return self._pair_combo.currentText().lower().split()[0]

    def _upconversion_wl(self) -> float:
        try:
            return self.window().process_review_tab.get_upconversion_wavelength()
        except Exception:
            return 1030.7

    def on_upconversion_changed(self) -> int:
        """Called by ProcessReviewTab when the shared upconversion
        wavelength spinbox changes. PR-SFG stays in nm through averaging
        and background subtraction and converts to wavenumber inside the
        BG Sub + Window step, so that step and everything downstream is
        invalidated for *every* matched set, not just the currently-viewed
        one — otherwise switching to a previously-processed set could
        silently show results computed with a stale wavelength. The
        currently-viewed set is re-run immediately if it had already been
        averaged; other sets simply lose their downstream step radios
        (handled automatically by set_matched_set()'s existing cached-step
        check) until reprocessed. Returns how many *other* (not
        currently-viewed) sets were invalidated, so the caller can tell
        the user reprocessing is needed.
        """
        downstream = ("bg_smooth", "fft_filter", "ifft", "normalization")
        stale_others = 0
        for idx, c in self._cache.items():
            had_downstream = any(step in c for step in downstream)
            for step in downstream:
                c.pop(step, None)
            if had_downstream and idx != self._matched_index:
                stale_others += 1
        if "averaged" in self._cache.get(self._matched_index, {}):
            self._auto_process_from("bg_smooth")
        return stale_others

    # ── Per-step plotters ─────────────────────────────────────────────────────

    def _show_sample(self) -> bool:
        p = self._pair_combo.currentText().lower()
        return "sample" in p or "both" in p

    def _show_reference(self) -> bool:
        p = self._pair_combo.currentText().lower()
        return "reference" in p or "both" in p

    def _show_signal(self) -> bool:
        return self._source_combo.currentText().lower() in ("signal", "both")

    def _show_background(self) -> bool:
        return self._source_combo.currentText().lower() in ("background", "both")

    def _plot_raw(self):
        if self._matched_set is None:
            return
        pair = self._pair()
        source = self._source()

        pairs = []
        if self._show_sample():
            pairs.append(("Sample", self._matched_set.signal,
                                self._matched_set.background))
        if self._show_reference():
            pairs.append(("Ref", self._matched_set.reference,
                                self._matched_set.reference_background))

        for pair_label, sig_src, bg_src in pairs:
            sig_role = "signal" if pair_label == "Sample" else "reference"
            bg_role  = "background" if pair_label == "Sample" else "ref_background"
            if self._show_signal() and sig_src:
                excluded = self._get_exclude_frames(self._matched_index, sig_role)
                for fid in sig_src.data["Frame"].unique():
                    fd = sig_src.frame(fid)
                    wl = fd["Wavelength"].to_numpy()
                    is_excluded = fid in excluded
                    line, = self.plot_widget.ax.plot(
                        wl, fd["Intensity"].to_numpy(),
                        alpha=0.2 if is_excluded else 0.8,
                        linestyle=":" if is_excluded else "-",
                        label=f"{pair_label} sig F{fid}" + (" (excluded)" if is_excluded else ""),
                    )
                    line._legend_group = (f"{pair_label} signal"
                                          + (" (excluded)" if is_excluded else ""))
                if self._show_spikes_checkbox.isChecked():
                    self._plot_spike_markers(sig_role, sig_src, excluded)
            if self._show_background() and bg_src:
                excluded = self._get_exclude_frames(self._matched_index, bg_role)
                for fid in bg_src.data["Frame"].unique():
                    fd = bg_src.frame(fid)
                    wl = fd["Wavelength"].to_numpy()
                    is_excluded = fid in excluded
                    line, = self.plot_widget.ax.plot(
                        wl, fd["Intensity"].to_numpy(),
                        linestyle=":" if is_excluded else "--",
                        alpha=0.2 if is_excluded else 0.6,
                        label=f"{pair_label} BG F{fid}" + (" (excluded)" if is_excluded else ""),
                    )
                    line._legend_group = (f"{pair_label} BG"
                                          + (" (excluded)" if is_excluded else ""))
                if self._show_spikes_checkbox.isChecked():
                    self._plot_spike_markers(bg_role, bg_src, excluded)
        self.plot_widget.set_labels(
            xlabel="Wavelength (nm)", ylabel="Intensity (counts)", title="Raw"
        )

    def _plot_spike_markers(self, role: str, raw_source, excluded_frames: set):
        """Overlays the points currently being flagged as cosmic-ray
        spikes (at their original raw values -- not the despiked/
        interpolated result) for a Raw/Despiked-step plot, so the user
        can see what the current despike settings would remove before
        committing to them. `role` is one of "signal"/"background"/
        "reference"/"ref_background", matching _get_despike_params'
        keys and the sig_role/bg_role values computed by callers."""
        if raw_source is None:
            return
        params = self._get_despike_params(role)
        try:
            masks = raw_source.flag_cosmic_rays(
                window=params.window, threshold_factor=params.threshold,
            )
        except Exception as e:
            logger.warning("Could not compute spike mask for %s: %s", role, e)
            return

        first = True
        for fid, mask in masks.items():
            if fid in excluded_frames or not np.any(mask):
                continue
            fd = raw_source.frame(fid)
            wl = fd["Wavelength"].to_numpy()[mask]
            y = fd["Intensity"].to_numpy()[mask]
            self.plot_widget.ax.plot(
                wl, y, marker="x", linestyle="none",
                markersize=8, markerfacecolor="red", markeredgecolor="red",
                markeredgewidth=2, zorder=7,
                label="Flagged spikes" if first else "_nolegend_",
            )
            first = False


    def _plot_despiked(self, data):
        pair = self._pair()
        source = self._source()

        raw_sources = {
            "signal": self._matched_set.signal if self._matched_set else None,
            "background": self._matched_set.background if self._matched_set else None,
            "reference": self._matched_set.reference if self._matched_set else None,
            "ref_background": self._matched_set.reference_background if self._matched_set else None,
        }

        pairs = []
        if self._show_sample():
            pairs.append(("Sample", data.signal, data.background))
        if self._show_reference():
            pairs.append(("Ref", data.reference, data.ref_background))

        for pair_label, sig_src, bg_src in pairs:
            sig_role = "signal" if pair_label == "Sample" else "reference"
            bg_role  = "background" if pair_label == "Sample" else "ref_background"
            if self._show_signal() and sig_src:
                excluded = self._get_exclude_frames(self._matched_index, sig_role)
                for fid in sig_src.data["Frame"].unique():
                    fd = sig_src.frame(fid)
                    wl = fd["Wavelength"].to_numpy()
                    is_excluded = fid in excluded
                    line, = self.plot_widget.ax.plot(
                        wl, fd["Intensity"].to_numpy(),
                        alpha=0.2 if is_excluded else 0.8,
                        linestyle=":" if is_excluded else "-",
                        label=f"{pair_label} sig F{fid}" + (" (excluded)" if is_excluded else ""),
                    )
                    line._legend_group = (f"{pair_label} signal"
                                          + (" (excluded)" if is_excluded else ""))
                if self._show_spikes_checkbox.isChecked():
                    self._plot_spike_markers(sig_role, raw_sources[sig_role], excluded)
            if self._show_background() and bg_src:
                excluded = self._get_exclude_frames(self._matched_index, bg_role)
                for fid in bg_src.data["Frame"].unique():
                    fd = bg_src.frame(fid)
                    wl = fd["Wavelength"].to_numpy()
                    is_excluded = fid in excluded
                    line, = self.plot_widget.ax.plot(
                        wl, fd["Intensity"].to_numpy(),
                        linestyle=":" if is_excluded else "--",
                        alpha=0.2 if is_excluded else 0.6,
                        label=f"{pair_label} BG F{fid}" + (" (excluded)" if is_excluded else ""),
                    )
                    line._legend_group = (f"{pair_label} BG"
                                          + (" (excluded)" if is_excluded else ""))
                if self._show_spikes_checkbox.isChecked():
                    self._plot_spike_markers(bg_role, raw_sources[bg_role], excluded)
        self.plot_widget.set_labels(
            xlabel="Wavelength (nm)", ylabel="Intensity (counts)", title="Despiked"
        )


    def _plot_averaged(self, data):
        wl = data.wavelength

        pairs = []
        if self._show_sample():
            pairs.append(("Sample", data.sig_avg, data.bg_avg))
        if self._show_reference():
            pairs.append(("Ref", data.ref_avg, data.ref_bg_avg))

        for pair_label, sig_y, bg_y in pairs:
            if self._show_signal() and sig_y is not None:
                self.plot_widget.ax.plot(wl, sig_y, label=f"{pair_label} signal")
            if self._show_background() and bg_y is not None:
                self.plot_widget.ax.plot(wl, bg_y, linestyle="--",
                                        alpha=0.7, label=f"{pair_label} BG")
        self.plot_widget.set_labels(
            xlabel="Wavelength (nm)", ylabel="Intensity (counts)", title="Averaged"
        )

    def _plot_bg_smooth(self, data):
        """data = BGSubtractedData. Plotted in nm: the subtraction runs on
        the native wavelength grid; the windowed deltas live on the
        uniform wavenumber grid, shown at each grid point's wavelength."""
        wl = data.wavelength
        view = self._view_combo.currentText()

        show_sample, show_ref = self._show_sample(), self._show_reference()

        if view == "Signal + Background":
            averaged = self._cache.get(self._matched_index, {}).get("averaged")
            if averaged is not None and len(averaged.bg_avg) == len(wl):
                # Raw (unsmoothed) backgrounds, faint, to judge the smoothing.
                if show_sample and self._bg_smoothing_editor.spec("sample").is_active:
                    self.plot_widget.ax.plot(wl, averaged.bg_avg, color="gray",
                                             alpha=0.3, linewidth=0.8)
                if show_ref and self._bg_smoothing_editor.spec("reference").is_active:
                    self.plot_widget.ax.plot(wl, averaged.ref_bg_avg, color="gray",
                                             alpha=0.3, linewidth=0.8, linestyle="--")
            if show_sample:
                self.plot_widget.ax.plot(wl, data.sig_sm,
                                        label="Signal (smoothed)")
                self.plot_widget.ax.plot(wl, data.bg_sm,
                                        linestyle="--", alpha=0.7,
                                        label="Background (smoothed)")
            if show_ref:
                self.plot_widget.ax.plot(wl, data.ref_sm,
                                        alpha=0.6, label="Reference (smoothed)")
                self.plot_widget.ax.plot(wl, data.ref_bg_sm,
                                        linestyle="--", alpha=0.5,
                                        label="Ref BG (smoothed)")
            if show_sample:
                # the markers fit the *sample* background's offset
                self._plot_bg_markers()
            title = "BG Subtraction — Signal + Background"
        else:
            # subtracted result + window on twin axis
            wl_grid = data.wavelength_grid
            if show_sample:
                self.plot_widget.ax.plot(wl_grid, data.sig_delta_windowed,
                                        label="Sample delta (windowed)")
            if show_ref:
                self.plot_widget.ax.plot(wl_grid, data.ref_delta_windowed,
                                        linestyle="--", alpha=0.7,
                                        label="Ref delta (windowed)")
            if show_sample:
                self.plot_widget.ax.plot(wl, data.sig_delta,
                                        alpha=0.3, linestyle=":",
                                        label="Sample delta (raw)")
            ax2 = self.plot_widget.ax.twinx()
            ax2.plot(wl_grid, data.window, color="gray",
                    linewidth=0.8, linestyle=":", label="Window")
            ax2.set_ylabel("Window weight", color="gray")
            ax2.set_ylim(-0.1, 1.3)
            window_type = self._pre_window_editor.window_type()
            title = (f"BG Subtraction — Subtracted result + window "
                     f"({window_type}: {WINDOW_TYPE_NAMES.get(window_type, '?')})")

        self.plot_widget.ax.axhline(0, color="gray", linewidth=0.5)
        self.plot_widget.set_labels(
            xlabel="Wavelength (nm)", ylabel="Intensity (counts)", title=title
        )

    def _plot_fft_filter(self, data):
        """data = FFTFilterData — time domain."""
        comp = self._component()
        t = data.time_axis *1e12  # convert to ps
        if comp in ("sample", "both"):
            self.plot_widget.ax.plot(t, data.sig_fft.imag,
                                     label="Signal FFT (imag)")
        if comp in ("reference", "both"):
            self.plot_widget.ax.plot(t, data.ref_fft.imag,
                                     linestyle="--", alpha=0.7,
                                     label="Reference FFT (imag)")
        # mask on twin axis
        ax2 = self.plot_widget.ax.twinx()
        ax2.plot(t, data.fft_mask, color="firebrick",
                 linewidth=0.8, linestyle=":", label="FFT mask")
        ax2.set_ylabel("Mask weight", color="firebrick")
        ax2.set_ylim(-0.1, 1.3)
        window_type = self._fft_window_editor.window_type()
        type_name = WINDOW_TYPE_NAMES.get(window_type, "?")
        self.plot_widget.set_labels(
            xlabel="Time (ps)", ylabel="FFT amplitude, imaginary (a.u.)",
            title=f"FFT + filter window — {window_type}: {type_name}"
        )

    def _plot_ifft(self, data):
        """data = FFTFilterData — wavenumber domain iFFT."""
        comp = self._component()
        wn = data.wavenumber
        if comp in ("sample", "both"):
            self.plot_widget.ax.plot(wn, data.sig_ifft.imag,
                                     label="Signal iFFT (imag)")
            self.plot_widget.ax.plot(wn, data.sig_ifft.real,
                                     linestyle="--", label="Signal iFFT (real)")
        if comp in ("reference", "both"):
            self.plot_widget.ax.plot(wn, data.ref_ifft.imag,
                                     alpha=0.7, label="Reference iFFT (imag)")
            self.plot_widget.ax.plot(wn, data.ref_ifft.real,
                                     linestyle="--", alpha=0.7, label="Reference iFFT (real)")
        self.plot_widget.ax.axhline(0, color="gray", linewidth=0.5)
        self.plot_widget.set_labels(
            xlabel="Wavenumber (cm$^{-1}$)", ylabel="Amplitude, real & imaginary (a.u.)",
            title="iFFT result (frequency domain)"
        )

    def _plot_normalization(self, data):
        """Option 3 — update line data in place rather than recreating.
        Lines are created once and stored in self._norm_lines.
        """
        import numpy as np
        wn       = data.wavenumber
        show_err = self._cb_errors.isChecked()

        # ── First call: create all lines ─────────────────────────────────────────
        if not self._norm_lines:
            ax = self.plot_widget.ax
            self._norm_lines["imag"] = ax.plot(
                wn, np.zeros_like(wn), label=r"Im($\chi^{(2)}$)")[0]
            self._norm_lines["real"] = ax.plot(
                wn, np.zeros_like(wn), linestyle="--", label=r"Re($\chi^{(2)}$)")[0]
            self._norm_lines["abs2"] = ax.plot(
                wn, np.zeros_like(wn), linestyle="-.", label="")[0]
            ax.axhline(0, color="gray", linewidth=0.5, linestyle="--")

            # twin axis for phase
            self._norm_ax2 = ax.twinx()
            self._norm_lines["phase"] = self._norm_ax2.plot(
                wn, np.zeros_like(wn), color="gray",
                linestyle=":", alpha=0.8, label="Phase (°)")[0]
            self._norm_lines["phase_fill"] = None
            self._norm_ax2.axhline(
                0, color="gray", linewidth=0.4, linestyle="--"   # 0° reference instead of 90°
            )
            self._norm_ax2.set_ylabel("Phase (°)", color="gray")

        # phase axis range depends on the current toggle, and the user can
        # change it after the first plot — so this is re-applied every call
        if self._phase_range_combo.currentData() == "0to360":
            self._norm_ax2.set_ylim(0, 360)
            self._norm_ax2.set_yticks([0, 45, 90, 135, 180, 225, 270, 315, 360])
        else:
            self._norm_ax2.set_ylim(-180, 180)
            self._norm_ax2.set_yticks([-180, -135, -90, -45, 0, 45, 90, 135, 180])

        # ── Update data and visibility ────────────────────────────────────────────
        ax = self.plot_widget.ax

        # imaginary
        y_imag = data.complex_chi.imag
        self._norm_lines["imag"].set_ydata(y_imag)
        self._norm_lines["imag"].set_visible(self._cb_imag.isChecked())

        # real
        y_real = data.complex_chi.real
        self._norm_lines["real"].set_ydata(y_real)
        self._norm_lines["real"].set_visible(self._cb_real.isChecked())

        # conventional — scaled to Im/Re amplitude
        y_abs2 = data.abs2
        ref_amp = max(
            np.abs(y_imag).max() if self._cb_imag.isChecked() else 0.0,
            np.abs(y_real).max() if self._cb_real.isChecked() else 0.0,
        )
        homo_max = np.abs(y_abs2).max()
        scale = (ref_amp / homo_max) if ref_amp > 0 and homo_max > 0 else 1.0
        self._norm_lines["abs2"].set_ydata(y_abs2 * scale)
        self._norm_lines["abs2"].set_label(rf"$|\chi^{{(2)}}|^2$ (×{scale:.2e})")
        self._norm_lines["abs2"].set_visible(self._cb_abs2.isChecked())

        # phase
        y_phase = data.phase
        y_phase = wrap_phase_for_plot(
            y_phase, self._phase_range_combo.currentData() == "0to360"
        )
        self._norm_lines["phase"].set_ydata(y_phase)
        self._norm_lines["phase"].set_visible(self._cb_phase.isChecked())
        self._norm_ax2.set_visible(self._cb_phase.isChecked())

        # ── Error bands — recreate each time (fill_between can't update in place)
        # remove old fills
        for coll in ax.collections[:]:
            coll.remove()
        for coll in self._norm_ax2.collections[:]:
            coll.remove()

        if show_err and data.n_frames > 1:
            if self._cb_imag.isChecked():
                ax.fill_between(wn, y_imag - data.imag_err,
                                y_imag + data.imag_err, alpha=0.3,
                                color=self._norm_lines["imag"].get_color())
            if self._cb_real.isChecked():
                ax.fill_between(wn, y_real - data.real_err,
                                y_real + data.real_err, alpha=0.3,
                                color=self._norm_lines["real"].get_color())
            if self._cb_abs2.isChecked():
                ax.fill_between(wn,
                                (y_abs2 - data.abs2_err) * scale,
                                (y_abs2 + data.abs2_err) * scale,
                                alpha=0.3,
                                color=self._norm_lines["abs2"].get_color())
            if self._cb_phase.isChecked():
                self._norm_ax2.fill_between(
                    wn, y_phase - data.phase_err,
                    y_phase + data.phase_err,
                    alpha=0.2, color="gray"
                )

        # legend: _apply_legend(), called by _refresh_plot() after this

        self.plot_widget.set_labels(
            xlabel="Wavenumber (cm$^{-1}$)",
            ylabel=r"$\chi^{(2)}$: Re / Im (a.u.)",
            title="Normalized PR-SFG result"
        )

    # ── Apply / Process ───────────────────────────────────────────────────────

    def _auto_process_from(self, step: str):
        """Debounced auto-reprocess triggered by parameter changes.
        Only reprocesses if the affected step is already cached
        (i.e. user has already run the pipeline at least once).
        """
        cache = self._cache.get(self._matched_index, {})
        prior_step = {
            "despiked":      None,
            "averaged":      "despiked",
            "bg_smooth":     "averaged",
            "fft_filter":    "bg_smooth",
            "ifft":          "fft_filter",
            "normalization": "fft_filter",
        }.get(step)

        # only auto-reprocess if prior step is already computed
        if prior_step is None or prior_step in cache:
            self._auto_process_step = step
            self._auto_process_timer.start()


    def _do_auto_process(self):
        step = getattr(self, "_auto_process_step", None)
        if step:
            self._run_from_step(step, emit_result=False)

    def _on_process(self):
        """Run the full pipeline from scratch."""
        self._cache.pop(self._matched_index, None)
        loading = show_loading(self, "Processing...")
        try:
            self._run_from_step("despiked", emit_result=True)
        finally:
            loading.close()

    def _run_from_step(self, from_step: str, emit_result: bool = False):
        """Run pipeline from from_step onward, using cached results for earlier steps."""
        from sfg_app2.processing.pr_sfg.steps import (
            step_despike, step_average, step_bg_smooth,
            step_fft_filter, step_normalize,
        )
        if self._matched_set is None or not self._matched_set.is_complete():
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Incomplete set",
                                "This set needs all four files to process.")
            return

        idx = self._matched_index
        if idx not in self._cache:
            self._cache[idx] = {}
        c = self._cache[idx]

        # invalidate from_step and all later steps
        order = ["despiked", "averaged", "bg_smooth",
                 "fft_filter", "ifft", "normalization"]
        invalidate = False
        for s in order:
            if s == from_step:
                invalidate = True
            if invalidate:
                c.pop(s, None)

        try:
            cfg = self._current_config()

            if "despiked" not in c:
                c["despiked"] = step_despike(
                    self._matched_set,
                    sig_params    = self._get_despike_params("signal"),
                    bg_params     = self._get_despike_params("background"),
                    ref_params    = self._get_despike_params("reference"),
                    ref_bg_params = self._get_despike_params("ref_background"),
                )
            if "averaged" not in c:
                c["averaged"] = step_average(c["despiked"], cfg)
            if "bg_smooth" not in c:
                cfg.bg_offset = self._fit_bg_offset(c["averaged"])
                c["bg_smooth"] = step_bg_smooth(c["averaged"], cfg)
            if "fft_filter" not in c:
                fft_data = step_fft_filter(c["bg_smooth"], cfg)
                c["fft_filter"] = fft_data
                c["ifft"] = fft_data   # same data, different view
            if "normalization" not in c:
                result = step_normalize(c["fft_filter"], cfg)
                result.metadata   = self._matched_set.signal.metadata.copy()
                result.history    = ["pr_sfg_processing"]
                result.provenance = self._build_provenance(cfg, result.n_frames)
                c["normalization"] = result

        except Exception as e:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(self, "Processing error", str(e))
            logger.error("PR-SFG step failed: %s", e, exc_info=True)
            return

        order = ["despiked", "averaged", "bg_smooth",
                "fft_filter", "ifft", "normalization"]
        enabled = {"raw"}
        for i, s in enumerate(order):
            if s in c:
                enabled.add(s)
                if i + 1 < len(order):
                    enabled.add(order[i + 1])   # next step becomes available

        for step, rb in self._step_radios.items():
            rb.setEnabled(step in enabled)

        self._refresh_plot()

        # emit result for Results tab
        if emit_result and "normalization" in c:
            self.processing_complete.emit(
                {self._matched_set.signal.path.name: c["normalization"]}
            )

    def _build_provenance(self, cfg, n_frames: int) -> dict:
        """Captures the actual PR-SFG processing parameters used, for the
        CSV export provenance header (see ProcessedResultsTab)."""
        ms = self._matched_set

        def name(f):
            return f.path.name if f is not None else None

        def desp(key):
            p = self._despike_params[key]
            return {"window": p["window"].value(), "threshold": p["threshold"].value()}

        return {
            "kind": "phase_resolved",
            "signal":               name(ms.signal),
            "background":           name(ms.background),
            "reference":            name(ms.reference),
            "reference_background": name(ms.reference_background),
            "despike": {
                "signal":               desp("signal"),
                "background":           desp("background"),
                "reference":            desp("reference"),
                "reference_background": desp("ref_background"),
            },
            "background_subtraction": {
                "bg_offset_degree":     self._bg_offset_degree.value(),
                "bg_offset_markers":    [list(pt) for pt in self._bg_markers],
                "bg_offset":            str(cfg.bg_offset) if cfg.bg_offset is not None else "None",
                "sig_smoothing_window": cfg.sig_smoothing_window,
                "sig_smoothing_order":  cfg.sig_smoothing_order,
            },
            # positions/widths in nm (pre-FFT) and ps (FFT mask)
            "pre_window": cfg.pre_window.to_dict(),
            "fft_filter": cfg.fft_window.to_dict(),
            "normalization": {
                "sample_exposure_s":    cfg.sample_exposure,
                "reference_exposure_s": cfg.reference_exposure,
                "phase_correction_deg": cfg.phase_correction_deg,
            },
            "bg_smoothing": {
                "sample":    cfg.bg_smoothing.to_dict(),
                "reference": cfg.ref_bg_smoothing.to_dict(),
            },
            "upconversion": {"wavelength_nm": cfg.upconversion_wavelength},
            "n_frames": n_frames,
            "excluded_frames": {
                "signal":               sorted(self._get_exclude_frames(self._matched_index, "signal")),
                "background":           sorted(self._get_exclude_frames(self._matched_index, "background")),
                "reference":            sorted(self._get_exclude_frames(self._matched_index, "reference")),
                "reference_background": sorted(self._get_exclude_frames(self._matched_index, "ref_background")),
            },
        }

    # ── Config ────────────────────────────────────────────────────────────────

    def _current_config(self):
        from sfg_app2.processing.pr_sfg import PRSFGConfig
        return PRSFGConfig(
            upconversion_wavelength = self._upconversion_wl(),
            bg_smoothing            = self._bg_smoothing_editor.spec("sample"),
            ref_bg_smoothing        = self._bg_smoothing_editor.spec("reference"),
            bg_smoothing_window     = 0,   # legacy Savitzky-Golay pair, unused
            bg_smoothing_order      = 0,
            sig_smoothing_window    = 0,   # disabled
            sig_smoothing_order     = 0,
            # bg_offset is resolved later, in _run_from_step(), once the
            # averaged background curve markers are fit against exists
            pre_window              = self._pre_window_editor.spec(),   # nm
            fft_window              = self._fft_window_editor.spec(),   # ps
            sample_exposure         = self._sample_exp.value(),
            reference_exposure      = self._ref_exp.value(),
            phase_correction_deg    = self._phase_corr.value(),
            exclude_frames          = self._exclude_frames_for_pipeline(),
        )

    def _exclude_frames_for_pipeline(self) -> dict:
        """Frame exclusions keyed the way step_average() looks them up.

        The panel keys the reference background "ref_background" (its
        despike/strip key), but the pipeline reads
        "reference_background" -- without this translation those
        exclusions are silently ignored.
        """
        excluded = dict(self._exclude_frames.get(self._matched_index, {}))
        if "ref_background" in excluded:
            excluded["reference_background"] = excluded.pop("ref_background")
        return excluded

    def notebook_config(self, upconversion_wavelength: float) -> dict:
        """Current parameters as plain scalars, for the notebook export.

        bg_offset is emitted *resolved*: the panel fits it from marker
        positions against the averaged background (see _run_from_step),
        so the markers alone would mean nothing in a notebook.
        """
        config = self._current_config()
        despike = self._get_despike_params("signal")
        # The offset is fit from plot markers against the averaged
        # background, so only a already-computed numeric result is
        # meaningful outside the app; markers alone aren't portable.
        cached = self._cache.get(self._matched_index, {}) if hasattr(self, "_cache") else {}
        averaged = cached.get("averaged")
        resolved_offset = self._fit_bg_offset(averaged) if averaged is not None else None
        return {
            "upconversion_wavelength": config.upconversion_wavelength or upconversion_wavelength,
            "despike_window": despike.window,
            "despike_threshold": despike.threshold,
            "bg_smoothing": self._bg_smoothing_editor.to_dict(),
            "bg_offset": resolved_offset if isinstance(resolved_offset, (int, float)) else None,
            "pre_window": config.pre_window.to_dict(),   # nm
            "fft_window": config.fft_window.to_dict(),   # ps
            "phase_correction_deg": config.phase_correction_deg,
            "sample_exposure": config.sample_exposure,
            "reference_exposure": config.reference_exposure,
            "exclude_frames": {role: sorted(frames)
                               for role, frames in config.exclude_frames.items()
                               if frames},
        }

    def _current_step(self) -> str:
        for step, rb in self._step_radios.items():
            if rb.isChecked():
                return step
        return "raw"

    # ── Public API ────────────────────────────────────────────────────────────

    def redraw_for_style_change(self):
        """Called after the global plotting style changes. Forcing
        _last_step to None makes _refresh_plot() take its own
        full_clear() + _norm_lines/_norm_ax2 reset branch, so the Axes
        and every line (including the normalization step's reused
        Line2D objects) are recreated fresh under the new rcParams
        instead of keeping their pre-restyle appearance.
        """
        self._last_step = None
        self._refresh_plot()

    def reset(self):
        """Discard all cached processing results. Call whenever the
        underlying matched sets are replaced (e.g. re-run from Load/Match
        after correcting the match table) — otherwise a row index reused
        by a new/corrected MatchedSet would still show stale results
        computed from the previous file assignment.
        """
        self._cache.clear()
        self._exclude_frames.clear()
        self._matched_set = None
        self._matched_index = -1
        self._last_step = None
        self._norm_lines.clear()
        self._norm_ax2 = None
        self.plot_widget.full_clear()
        self.plot_widget.canvas.draw_idle()

    def set_matched_set(self, matched_set, index: int):
        self._matched_set   = matched_set
        self._matched_index = index
        self._last_step     = None
        self._norm_lines.clear()
        self._norm_ax2 = None

        sources = {
            "signal": matched_set.signal, "background": matched_set.background,
            "reference": matched_set.reference, "ref_background": matched_set.reference_background,
        } if matched_set else {}
        for component, strip in self._exclude_strips.items():
            source = sources.get(component)
            frame_ids = sorted(source.data["Frame"].unique()) if source else []
            strip.blockSignals(True)
            strip.set_frame_ids(frame_ids)
            strip.set_excluded_frames(self._get_exclude_frames(index, component))
            strip.blockSignals(False)

        cached = self._cache.get(index, {})
        for step, rb in self._step_radios.items():
            rb.setEnabled(step in {"raw", "despiked"} or step in cached)

        self._step_radios["despiked"].setChecked(True)
        self._on_step_changed()

        # auto-run despiking immediately if not already cached
        if "despiked" not in self._cache.get(index, {}):
            self._auto_process_step = "despiked"
            self._auto_process_timer.start()

    # --- helpers --------------------------------
    def _pair(self) -> str:
        return self._pair_combo.currentText().lower()   # "sample pair"/"reference pair"/"both pairs"

    def _source(self) -> str:
        return self._source_combo.currentText().lower() # "signal"/"background"/"both"
