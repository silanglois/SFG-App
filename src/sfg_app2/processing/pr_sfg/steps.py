from __future__ import annotations
import logging
from dataclasses import dataclass, field

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.signal import savgol_filter

from .config import PRSFGConfig
from .windows import build_window
from sfg_app2.processing.baseline import _resolve_offset
from sfg_app2.processing.smoothing import smooth

logger = logging.getLogger(__name__)


# ── Data classes — one per pipeline stage ─────────────────────────────────────

@dataclass
class DeSpikeParams:
    window: int = 20
    threshold: float = 15.0

@dataclass
class DespikedData:
    """Raw frames with spikes removed. Direct output of step_despike."""
    signal:           object   # ProcessedSpectrum or DataFile
    background:       object
    reference:        object
    ref_background:   object


@dataclass
class AveragedData:
    """Per-component averaged intensities on the signal's native
    wavelength (pixel) axis -- no wavenumber conversion yet, that happens
    after background subtraction. Signal keeps per-frame arrays for error
    statistics at normalization.
    """
    wavelength:       np.ndarray          # native axis (nm), as in the file
    sig_frames:       list[np.ndarray]    # per-frame signal (not smoothed)
    sig_avg:          np.ndarray          # mean across frames
    bg_avg:           np.ndarray
    ref_avg:          np.ndarray
    ref_bg_avg:       np.ndarray
    n_sig_frames:     int


@dataclass
class BGSubtractedData:
    """Background subtraction (native nm grid), then conversion +
    interpolation to a uniform wavenumber grid, then the pre-FFT window.
    """
    # ── native wavelength grid ────────────────────────────────────────────────
    wavelength:             np.ndarray    # nm, native axis
    sig_sm:                 np.ndarray    # smoothed components
    bg_sm:                  np.ndarray    # (sample bg includes bg_offset)
    ref_sm:                 np.ndarray
    ref_bg_sm:              np.ndarray
    sig_delta:              np.ndarray    # signal - background
    ref_delta:              np.ndarray
    # ── uniform wavenumber grid ───────────────────────────────────────────────
    wavenumber:             np.ndarray    # uniform grid, max→min (cm⁻¹)
    wavelength_grid:        np.ndarray    # nm of each wavenumber-grid point
    window:                 np.ndarray    # pre-FFT window weights
    sig_delta_windowed:     np.ndarray    # interpolated delta × window
    ref_delta_windowed:     np.ndarray
    sig_frames_delta_windowed: list[np.ndarray]   # per-frame, same treatment


@dataclass
class FFTFilterData:
    """FFT → mask → iFFT intermediate arrays.
    Step 5 (time domain view) and step 6 (wavenumber view) both use this.
    """
    wavenumber:         np.ndarray    # same grid as upstream
    time_axis:          np.ndarray    # for FFT time-domain plots
    fft_mask:           np.ndarray    # the filter window (real)
    # signal
    sig_fft:            np.ndarray    # complex, shifted to centre
    sig_fft_masked:     np.ndarray    # complex, after mask
    sig_ifft:           np.ndarray    # complex, in freq domain
    sig_ifft_frames:    list[np.ndarray]   # per-frame iFFT
    # reference
    ref_fft:            np.ndarray
    ref_fft_masked:     np.ndarray
    ref_ifft:           np.ndarray


# ── Internal helpers ──────────────────────────────────────────────────────────

def _to_wavenumber(wavelength_nm: np.ndarray, upconversion_nm: float) -> np.ndarray:
    bad = wavelength_nm <= 0
    if bad.any():
        # Same reasoning as ProcessedSpectrum.upconvert_to_wavenumber(): this
        # becomes the x-axis grid for CubicSpline right after, which requires
        # finite values -- a NaN here would just relocate the crash into a
        # much more confusing one, so raise clearly instead.
        raise ValueError(
            f"{int(bad.sum())} wavelength value(s) are zero or negative "
            "(physically invalid) -- can't convert to wavenumber. This "
            "usually means the source file's data is corrupt."
        )
    return (1e7 / wavelength_nm) - (1e7 / upconversion_nm)


def _interpolate(wavenumber_raw: np.ndarray,
                 intensity: np.ndarray,
                 n_pts: int) -> tuple[np.ndarray, np.ndarray]:
    """Cubic spline interpolation to uniform wavenumber grid (max → min)."""
    wn_uniform = np.linspace(wavenumber_raw.max(), wavenumber_raw.min(), n_pts)
    # CubicSpline requires ascending x — sort (the file may list
    # wavelengths either way round); the result is on the max→min grid
    order = np.argsort(wavenumber_raw)
    cs = CubicSpline(wavenumber_raw[order], np.asarray(intensity)[order])
    return wn_uniform, cs(wn_uniform)


def _smooth(y: np.ndarray, window: int, order: int) -> np.ndarray:
    if window <= 0 or order <= 0:
        return y
    if window % 2 == 0:
        window += 1
    return savgol_filter(y, window, order)


def _fft_pipeline(delta_windowed: np.ndarray,
                  fft_mask: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Returns (fft_shifted, fft_masked, ifft)."""
    n = len(delta_windowed)
    fft_sh = np.roll(np.fft.fft(delta_windowed), n // 2)
    fft_masked = fft_sh * fft_mask
    return fft_sh, fft_masked, np.fft.ifft(fft_masked)


def _phase_degrees(z: np.ndarray) -> np.ndarray:
    """Phase in [-180, 180] degrees."""
    return np.degrees(np.arctan2(z.imag, z.real))


def _normalize_chi(sig_ifft: np.ndarray,
                   ref_ifft: np.ndarray,
                   sample_exp: float,
                   ref_exp: float,
                   phase_corr_deg: float) -> np.ndarray:
    phi = np.deg2rad(phase_corr_deg)
    phase_factor = 1j * (np.cos(phi) + 1j * np.sin(phi))

    zero_mask = ref_ifft == 0
    if zero_mask.any():
        logger.warning(
            "Reference iFFT is exactly zero at %d of %d point(s) (often from "
            "the FFT filter window zeroing that band); normalized chi is set "
            "to NaN there instead of diverging to infinity.",
            int(zero_mask.sum()), len(zero_mask),
        )
    with np.errstate(divide="ignore", invalid="ignore"):
        chi = (sig_ifft / ref_ifft) * (ref_exp / sample_exp) * phase_factor
    if zero_mask.any():
        chi = np.where(zero_mask, np.nan + 1j * np.nan, chi)
    return chi


# ── Step functions ────────────────────────────────────────────────────────────

def step_despike(
    matched_set,
    sig_params:    DeSpikeParams,
    bg_params:     DeSpikeParams,
    ref_params:    DeSpikeParams,
    ref_bg_params: DeSpikeParams,
) -> DespikedData:
    """Step 1 — remove cosmic rays from each component independently."""
    return DespikedData(
        signal         = matched_set.signal.remove_cosmic_rays(
                             sig_params.window, sig_params.threshold),
        background     = matched_set.background.remove_cosmic_rays(
                             bg_params.window, bg_params.threshold),
        reference      = matched_set.reference.remove_cosmic_rays(
                             ref_params.window, ref_params.threshold),
        ref_background = matched_set.reference_background.remove_cosmic_rays(
                             ref_bg_params.window, ref_bg_params.threshold),
    )


def step_average(
    despiked: DespikedData,
    config: PRSFGConfig,
) -> AveragedData:
    """Step 2 — average frames on the native wavelength axis. No
    conversion to wavenumber happens here (see step_bg_smooth). Signal
    keeps per-frame arrays for downstream error statistics.
    """
    exclude = config.exclude_frames or {}
    excluded_sig = set(exclude.get("signal") or [])

    sig_df = despiked.signal
    included_fids = [fid for fid in sig_df.data["Frame"].unique() if fid not in excluded_sig]
    if not included_fids:
        raise ValueError("exclude_frames would exclude every signal frame")

    # wavelength axis from signal's first *included* frame; every
    # component is assumed to share the same detector pixel axis
    wavelength = sig_df.frame(included_fids[0])["Wavelength"].to_numpy(dtype=float)
    n = len(wavelength)

    def check_len(arr: np.ndarray, what: str) -> np.ndarray:
        if len(arr) != n:
            raise ValueError(
                f"{what} has {len(arr)} points but the signal has {n} -- "
                "all four files must share the same wavelength axis."
            )
        return arr

    sig_frames = [
        check_len(sig_df.frame(fid)["Intensity"].to_numpy(dtype=float), f"Signal frame {fid}")
        for fid in included_fids
    ]
    sig_avg = np.mean(sig_frames, axis=0)

    def avg_component(comp, role: str, label: str) -> np.ndarray:
        intensity = comp.average_spectrum(
            exclude_frames=exclude.get(role)
        ).frame(1)["Intensity"].to_numpy(dtype=float)
        return check_len(intensity, label)

    return AveragedData(
        wavelength   = wavelength,
        sig_frames   = sig_frames,
        sig_avg      = sig_avg,
        bg_avg       = avg_component(despiked.background, "background", "Background"),
        ref_avg      = avg_component(despiked.reference, "reference", "Reference"),
        ref_bg_avg   = avg_component(despiked.ref_background, "reference_background",
                                     "Reference background"),
        n_sig_frames = len(sig_frames),
    )


def step_bg_smooth(
    averaged: AveragedData,
    config: PRSFGConfig,
) -> BGSubtractedData:
    """Step 3 — background subtraction + window.

    1. Smooth the backgrounds (config.bg_smoothing / ref_bg_smoothing)
       and, optionally, signal/reference (Savitzky-Golay), add bg_offset
       (resolved against the *wavelength* axis) and subtract -- all on the
       native nm grid.
    2. Convert the deltas to wavenumber and interpolate them onto a
       uniform grid (the FFT needs uniform spacing).
    3. Apply the pre-FFT window, whose nm positions snap to the nearest
       point of that grid.

    Every operation is linear, so averaging still commutes through it
    (see step_normalize).
    """
    wl = averaged.wavelength

    bg_spec, ref_bg_spec = config.effective_bg_smoothing()
    bg_sm     = smooth(averaged.bg_avg,     bg_spec)
    ref_bg_sm = smooth(averaged.ref_bg_avg, ref_bg_spec)
    sig_sm    = _smooth(averaged.sig_avg,    config.sig_smoothing_window, config.sig_smoothing_order)
    ref_sm    = _smooth(averaged.ref_avg,    config.sig_smoothing_window, config.sig_smoothing_order)
    sig_frames_sm = [
        _smooth(f, config.sig_smoothing_window, config.sig_smoothing_order)
        for f in averaged.sig_frames
    ]

    bg_total  = bg_sm + _resolve_offset(wl, config.bg_offset)
    sig_delta = sig_sm - bg_total
    ref_delta = ref_sm - ref_bg_sm

    # ── convert to a uniform wavenumber grid ──────────────────────────────────
    wn_raw = _to_wavenumber(wl, config.upconversion_wavelength)
    n_pts = config.n_interpolation_points or len(wn_raw)
    wn_uniform, sig_delta_wn = _interpolate(wn_raw, sig_delta, n_pts)
    _, ref_delta_wn = _interpolate(wn_raw, ref_delta, n_pts)
    frames_delta_wn = [_interpolate(wn_raw, f - bg_total, n_pts)[1] for f in sig_frames_sm]

    wavelength_grid = 1e7 / (wn_uniform + 1e7 / config.upconversion_wavelength)
    win = build_window(wavelength_grid, config.pre_window)

    return BGSubtractedData(
        wavelength          = wl,
        sig_sm              = sig_sm,
        bg_sm               = bg_total,
        ref_sm              = ref_sm,
        ref_bg_sm           = ref_bg_sm,
        sig_delta           = sig_delta,
        ref_delta           = ref_delta,
        wavenumber          = wn_uniform,
        wavelength_grid     = wavelength_grid,
        window              = win,
        sig_delta_windowed  = sig_delta_wn * win,
        ref_delta_windowed  = ref_delta_wn * win,
        sig_frames_delta_windowed = [f * win for f in frames_delta_wn],
    )


SPEED_OF_LIGHT_CM_S = 2.99792458e10


def fft_time_axis(wavenumber: np.ndarray) -> np.ndarray:
    """Delay (s) of each bin of the centred FFT of a spectrum sampled on
    the uniform `wavenumber` grid: bin n//2 is zero delay (that is where
    _fft_pipeline rolls DC to), spacing 1 / (n · Δσ · c)."""
    n = len(wavenumber)
    d_sigma = abs(wavenumber[-1] - wavenumber[0]) / (n - 1)
    dt = 1.0 / (n * d_sigma * SPEED_OF_LIGHT_CM_S)
    return (np.arange(n) - n // 2) * dt


def step_fft_filter(
    bg_sub: BGSubtractedData,
    config: PRSFGConfig,
) -> FFTFilterData:
    """Step 4 — FFT each windowed delta, apply the time-domain mask
    (positions in ps, snapped to the nearest bin), iFFT.
    Both the time-domain view (step 5) and wavenumber view (step 6)
    use the arrays produced here.
    """
    time_axis = fft_time_axis(bg_sub.wavenumber)
    f_mask = build_window(time_axis * 1e12, config.fft_window)

    sig_fft,     sig_fft_masked,     sig_ifft     = _fft_pipeline(bg_sub.sig_delta_windowed, f_mask)
    ref_fft,     ref_fft_masked,     ref_ifft     = _fft_pipeline(bg_sub.ref_delta_windowed, f_mask)

    # per-frame iFFT for signal (error statistics at normalization)
    sig_ifft_frames = [
        _fft_pipeline(frame_delta, f_mask)[2]
        for frame_delta in bg_sub.sig_frames_delta_windowed
    ]

    return FFTFilterData(
        wavenumber       = bg_sub.wavenumber,
        time_axis        = time_axis,
        fft_mask         = f_mask,
        sig_fft          = sig_fft,
        sig_fft_masked   = sig_fft_masked,
        sig_ifft         = sig_ifft,
        sig_ifft_frames  = sig_ifft_frames,
        ref_fft          = ref_fft,
        ref_fft_masked   = ref_fft_masked,
        ref_ifft         = ref_ifft,
    )


def step_normalize(
    fft_data: FFTFilterData,
    config: PRSFGConfig,
) -> "PRSFGResult":
    """Step 5 — normalize sample by reference, compute per-frame statistics.

    complex_chi is computed from the per-frame mean rather than also
    computing a separate "normalize the once-averaged signal" version --
    every step upstream (smoothing, background subtraction,
    interpolation, windowing, FFT/mask/iFFT, and normalization by the
    fixed reference) is linear, so those two are mathematically
    identical anyway (averaging commutes through every linear step).
    Phase and |χ⁽²⁾|² are NONLINEAR functions of chi, so
    they're always derived from that same single averaged chi -- never
    by averaging each frame's own phase/intensity, which would be a
    systematically biased-high estimator for |χ⁽²⁾|²
    (E[|X|^2] >= |E[X]|^2, Jensen's inequality) and wraparound-prone
    for phase. Only the *spread* across frames (the error bars) needs
    the per-frame decomposition.
    """
    from .result import PRSFGResult

    # per-frame normalization -- both the point estimate and the error
    # statistics come from this one decomposition
    per_frame = [
        _normalize_chi(
            f, fft_data.ref_ifft,
            config.sample_exposure, config.reference_exposure,
            config.phase_correction_deg,
        )
        for f in fft_data.sig_ifft_frames
    ]

    n_frames = len(per_frame)
    stack = np.array(per_frame)
    chi_avg = stack.mean(axis=0)
    phase = _phase_degrees(chi_avg)
    abs2 = chi_avg.real**2 + chi_avg.imag**2

    if n_frames > 1:
        factor    = 1.96 / np.sqrt(n_frames)
        real_err  = stack.real.std(axis=0) * factor
        imag_err  = stack.imag.std(axis=0) * factor
        phases    = np.array([_phase_degrees(f) for f in per_frame])
        abs2_per_frame = np.array([f.real**2 + f.imag**2 for f in per_frame])
        phase_err    = phases.std(axis=0) * factor
        abs2_err = abs2_per_frame.std(axis=0) * factor
    else:
        zeros = np.zeros(len(fft_data.wavenumber))
        real_err = imag_err = phase_err = abs2_err = zeros

    return PRSFGResult(
        wavenumber   = fft_data.wavenumber,
        complex_chi  = chi_avg,
        phase        = phase,
        abs2     = abs2,
        real_err     = real_err,
        imag_err     = imag_err,
        phase_err    = phase_err,
        abs2_err = abs2_err,
        n_frames     = n_frames,
    )