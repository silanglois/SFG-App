from __future__ import annotations
from dataclasses import dataclass, field

from sfg_app2.processing.smoothing import SmoothingSpec
from sfg_app2.processing.utils import OffsetSpec
from .windows import WindowSpec


@dataclass
class PRSFGConfig:
    """All parameters for the PR-SFG processing pipeline.
    Mirrors the configurable values in the original processing script.
    """
    # ── Upconversion ──────────────────────────────────────────────────────────
    upconversion_wavelength: float = 1030.7   # nm (wv in original script)

    # ── Interpolation ─────────────────────────────────────────────────────────
    # None = use same number of points as input
    n_interpolation_points: int | None = None

    # ── Smoothing — background ────────────────────────────────────────────────
    # Any registered method (processing/smoothing.py), separately for the
    # sample and the reference background. An inactive bg_smoothing falls
    # back to the legacy Savitzky-Golay window/order pair below (which then
    # applies to both backgrounds, as it always did) -- see
    # effective_bg_smoothing().
    bg_smoothing: SmoothingSpec = field(default_factory=SmoothingSpec)
    ref_bg_smoothing: SmoothingSpec = field(default_factory=SmoothingSpec)
    bg_smoothing_window: int = 0     # LengthSm — must be odd (legacy)
    bg_smoothing_order: int = 3      # orderSm (legacy)

    # ── Smoothing — signal / reference (Savitzky-Golay) ──────────────────────
    sig_smoothing_window: int = 0    # LengthSm2 — must be odd, 0 = no smoothing
    sig_smoothing_order: int = 2     # orderSm2

    # ── Background offset ─────────────────────────────────────────────────────
    bg_offset: OffsetSpec = None     # OffSetBg — added to sample bg (None/float/coeffs)

    # ── Pre-FFT window (nm) ──────────────────────────────────────────────────
    # Applied to the background-subtracted delta after it has been
    # converted to the uniform wavenumber grid. Positions/widths are in nm
    # and snap to the nearest grid point; start/end None = the data edge.
    pre_window: WindowSpec = field(default_factory=lambda: WindowSpec(
        window_type=3, start=None, end=None, hg_left=1.0, hg_right=1.0,
    ))

    # ── FFT mask window (ps) ──────────────────────────────────────────────────
    # 1: Box-Car
    # 2: Box-Car + Happ-Genzel (left edge only)
    # 3: Double Happ-Genzel (both edges)
    # 4: Masking Happ-Genzel (with attenuated region)
    # Positions/widths in ps on the FFT time axis (0 = zero delay).
    fft_window: WindowSpec = field(default_factory=lambda: WindowSpec(
        window_type=3, start=1.0, end=3.6, hg_left=0.3, hg_right=0.3,
        mask_start=5.0, mask_end=5.3, mask_transition=0.15, mask_factor=0.08,
    ))

    # ── Exposure times ────────────────────────────────────────────────────────
    sample_exposure: float = 300.0   # seconds
    reference_exposure: float = 30.0   # seconds

    # ── Phase correction ──────────────────────────────────────────────────────
    phase_correction_deg: float = 0.0   # phase_corr — additional rotation in degrees

    # ── Despiking ─────────────────────────────────
    despike: bool = True
    despike_window: int = 50
    despike_threshold: float = 10

    # ── Frame exclusion ────────────────────────────
    # keys: "signal"/"background"/"reference"/"reference_background"
    exclude_frames: dict = field(default_factory=dict)

    def __post_init__(self):
        self.bg_smoothing = SmoothingSpec.from_dict(self.bg_smoothing)
        self.ref_bg_smoothing = SmoothingSpec.from_dict(self.ref_bg_smoothing)
        self.pre_window = WindowSpec.from_dict(self.pre_window)
        self.fft_window = WindowSpec.from_dict(self.fft_window)
        if self.bg_smoothing_window > 0 and self.bg_smoothing_window % 2 == 0:
            self.bg_smoothing_window += 1
        if self.sig_smoothing_window > 0 and self.sig_smoothing_window % 2 == 0:
            self.sig_smoothing_window += 1

    def effective_bg_smoothing(self) -> tuple[SmoothingSpec, SmoothingSpec]:
        """(sample, reference) background smoothing actually applied."""
        if (not self.bg_smoothing.is_active and not self.ref_bg_smoothing.is_active
                and self.bg_smoothing_window > 0 and self.bg_smoothing_order > 0):
            legacy = SmoothingSpec("savgol", {"window": self.bg_smoothing_window,
                                              "order": self.bg_smoothing_order})
            return legacy, legacy
        return self.bg_smoothing, self.ref_bg_smoothing
