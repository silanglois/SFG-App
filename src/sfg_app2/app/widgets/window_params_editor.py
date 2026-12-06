"""Editor for a PR-SFG `WindowSpec` (type + geometry), in physical units.

Used twice by PRSFGPanel: once for the pre-FFT window (nm) and once for
the FFT mask (ps). Values are entered in the step's own units; the
pipeline snaps them to the nearest data point (`build_window`).
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLabel,
    QVBoxLayout, QWidget,
)

from sfg_app2.processing.pr_sfg.windows import (
    WINDOW_TYPE_FIELDS, WINDOW_TYPE_NAMES, WindowSpec,
)

_TYPE_TOOLTIP = (
    "1 — Box-Car: hard cutoff at Start/End, no taper.\n"
    "2 — Box-Car + HG: soft taper on the left edge only (HG L).\n"
    "3 — Double HG: soft taper on both edges (HG L and HG R).\n"
    "4 — Masking HG: type 2's left taper, plus an attenuated notch\n"
    "     region (Mask start/end/transition/factor) inside the passband."
)


class WindowParamsEditor(QWidget):
    """Type combo plus one row per WindowSpec field, showing only the
    rows the selected type reads. `unit` is the axis unit shown as the
    spinbox suffix; with `allow_edge_default`, Start/End can be set to
    "data edge" (None) by stepping to the bottom of their range.
    """

    changed = Signal()

    def __init__(self, unit: str, spec: WindowSpec | None = None,
                 allow_edge_default: bool = False, decimals: int = 3,
                 parent=None):
        super().__init__(parent)
        self._unit = unit
        self._allow_edge = allow_edge_default

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("Type:"))
        self.type_combo = QComboBox()
        self.type_combo.setToolTip(_TYPE_TOOLTIP)
        for val, name in WINDOW_TYPE_NAMES.items():
            self.type_combo.addItem(f"{val} — {name}", userData=val)
        type_row.addWidget(self.type_combo)
        type_row.addStretch()
        outer.addLayout(type_row)

        grid = QGridLayout()
        self._rows: dict[str, tuple[QLabel, QDoubleSpinBox]] = {}
        for row_idx, (field, label, tooltip) in enumerate([
            ("start", "Start", "Start of the passband."),
            ("end", "End", "End of the passband."),
            ("hg_left", "HG L", "Width of the Happ-Genzel taper at the left (low) edge."),
            ("hg_right", "HG R", "Width of the Happ-Genzel taper at the right (high) edge."),
            ("mask_start", "Mask start", "Start of the attenuated region within the passband."),
            ("mask_end", "Mask end", "End of the attenuated region within the passband."),
            ("mask_transition", "Mask transition",
             "HG taper width into and out of the masked region."),
            ("mask_factor", "Mask factor", "Attenuation level inside the masked region (0-1)."),
        ]):
            sb = QDoubleSpinBox()
            if field == "mask_factor":
                sb.setRange(0.0, 1.0)
                sb.setDecimals(2)
                sb.setSingleStep(0.01)
                text = f"{label}:"
            else:
                is_width = field in ("hg_left", "hg_right", "mask_transition")
                sb.setDecimals(decimals)
                sb.setRange(0.0 if is_width else -1e4, 1e4)
                sb.setSingleStep(0.1)
                sb.setSuffix(f" {unit}")
                text = f"{label} ({unit}):"
                if field in ("start", "end") and allow_edge_default:
                    # the minimum (0, never a real wavelength) = data edge
                    sb.setMinimum(0.0)
                    sb.setSpecialValueText("data edge")
                    tooltip += " Set to 0 for the data edge."
            tooltip += " Snapped to the nearest data point."
            lbl = QLabel(text)
            lbl.setToolTip(tooltip)
            sb.setToolTip(tooltip)
            grid.addWidget(lbl, row_idx, 0)
            grid.addWidget(sb, row_idx, 1)
            self._rows[field] = (lbl, sb)
        outer.addLayout(grid)

        self.set_spec(spec or WindowSpec())

        self.type_combo.currentIndexChanged.connect(self._update_visibility)
        self.type_combo.currentIndexChanged.connect(self.changed)
        for _, sb in self._rows.values():
            sb.valueChanged.connect(self.changed)

    # ── API ───────────────────────────────────────────────────────────────────

    def spinbox(self, field: str) -> QDoubleSpinBox:
        return self._rows[field][1]

    def window_type(self) -> int:
        return self.type_combo.currentData()

    def spec(self) -> WindowSpec:
        values = {}
        for field, (_, sb) in self._rows.items():
            v = sb.value()
            if field in ("start", "end") and self._allow_edge and v <= sb.minimum():
                v = None
            values[field] = v
        return WindowSpec(window_type=self.window_type(), **values)

    def set_spec(self, spec: WindowSpec) -> None:
        """Load a spec without emitting `changed` per field."""
        spec = WindowSpec.from_dict(spec)
        self.blockSignals(True)
        try:
            idx = self.type_combo.findData(spec.window_type)
            self.type_combo.setCurrentIndex(max(idx, 0))
            for field, (_, sb) in self._rows.items():
                v = getattr(spec, field)
                if v is None:
                    v = sb.minimum()
                sb.setValue(v)
        finally:
            self.blockSignals(False)
        self._update_visibility()

    # ── internals ─────────────────────────────────────────────────────────────

    def _update_visibility(self):
        needed = WINDOW_TYPE_FIELDS.get(self.window_type(), set())
        for field, (lbl, sb) in self._rows.items():
            visible = field in needed
            lbl.setVisible(visible)
            sb.setVisible(visible)
