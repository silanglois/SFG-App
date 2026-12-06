"""Tests for src/sfg_app2/processing/pr_sfg/steps.py::step_normalize --
pure-Python physics, no Qt involved.

Run with:
    uv run pytest tests/test_pr_sfg_steps.py -v
"""
import numpy as np

from sfg_app2.processing.pr_sfg.steps import step_normalize, FFTFilterData, _normalize_chi
from sfg_app2.processing.pr_sfg.config import PRSFGConfig


def _make_fft_data(sig_ifft_frames, ref_ifft, wavenumber):
    """Minimal synthetic FFTFilterData -- step_normalize only reads
    wavenumber/ref_ifft/sig_ifft_frames; the rest of the dataclass's
    fields (from earlier pipeline stages) are irrelevant here, so they
    get harmless placeholder values."""
    n = len(wavenumber)
    dummy_complex = np.zeros(n, dtype=complex)
    dummy_real = np.zeros(n)
    return FFTFilterData(
        wavenumber=wavenumber,
        time_axis=dummy_real,
        fft_mask=dummy_real,
        sig_fft=dummy_complex,
        sig_fft_masked=dummy_complex,
        sig_ifft=np.mean(sig_ifft_frames, axis=0),
        sig_ifft_frames=sig_ifft_frames,
        ref_fft=dummy_complex,
        ref_fft_masked=dummy_complex,
        ref_ifft=ref_ifft,
    )


def test_step_normalize_single_frame_has_zero_error():
    wavenumber = np.linspace(2800, 3400, 50)
    ref_ifft = np.full(50, 2.0 + 0j)
    frame = np.full(50, 1.0 + 0.5j)
    fft_data = _make_fft_data([frame], ref_ifft, wavenumber)
    config = PRSFGConfig()

    result = step_normalize(fft_data, config)

    assert result.n_frames == 1
    np.testing.assert_array_equal(result.real_err, 0.0)
    np.testing.assert_array_equal(result.imag_err, 0.0)
    np.testing.assert_array_equal(result.phase_err, 0.0)
    np.testing.assert_array_equal(result.abs2_err, 0.0)
    assert np.all(np.isfinite(result.complex_chi))
    assert np.all(np.isfinite(result.phase))
    assert np.all(np.isfinite(result.abs2))


def test_step_normalize_matches_direct_per_frame_average():
    """complex_chi should be exactly the mean of each frame's own
    normalized chi (this is the whole point of the consolidation --
    there's only one central-value convention now)."""
    rng = np.random.default_rng(1)
    n = 40
    wavenumber = np.linspace(2800, 3400, n)
    ref_ifft = np.full(n, 3.0 + 0j)
    config = PRSFGConfig(sample_exposure=2.0, reference_exposure=5.0, phase_correction_deg=15.0)

    frames = [rng.normal(0, 1, n) + 1j * rng.normal(0, 1, n) for _ in range(8)]
    fft_data = _make_fft_data(frames, ref_ifft, wavenumber)

    result = step_normalize(fft_data, config)

    per_frame_chi = [
        _normalize_chi(f, ref_ifft, config.sample_exposure,
                       config.reference_exposure, config.phase_correction_deg)
        for f in frames
    ]
    expected_chi = np.mean(per_frame_chi, axis=0)

    np.testing.assert_allclose(result.complex_chi, expected_chi)
    np.testing.assert_allclose(result.phase, np.degrees(np.arctan2(expected_chi.imag, expected_chi.real)))
    np.testing.assert_allclose(result.abs2, expected_chi.real**2 + expected_chi.imag**2)


def test_step_normalize_conventional_avoids_incoherent_averaging_bias():
    """abs2 (|mean(chi)|^2) must be <= the naive per-frame-averaged
    |chi_i|^2 for noisy frames -- Jensen's inequality
    (E[|X|^2] >= |E[X]|^2), and strictly less on average whenever
    there's real frame-to-frame noise. This is exactly the systematic
    upward bias the old (removed) conventional_avg field used to have."""
    rng = np.random.default_rng(0)
    n = 60
    wavenumber = np.linspace(2800, 3400, n)
    ref_ifft = np.full(n, 3.0 + 0j)
    config = PRSFGConfig(sample_exposure=1.0, reference_exposure=1.0, phase_correction_deg=0.0)

    n_frames = 20
    frames = [
        np.full(n, 4.0 + 2.0j) + rng.normal(0, 2.0, n) + 1j * rng.normal(0, 2.0, n)
        for _ in range(n_frames)
    ]
    fft_data = _make_fft_data(frames, ref_ifft, wavenumber)

    result = step_normalize(fft_data, config)

    per_frame_chi = [
        _normalize_chi(f, ref_ifft, config.sample_exposure,
                       config.reference_exposure, config.phase_correction_deg)
        for f in frames
    ]
    naive_abs2_avg = np.mean([np.abs(c)**2 for c in per_frame_chi], axis=0)

    assert np.all(result.abs2 <= naive_abs2_avg + 1e-9)
    assert np.mean(result.abs2) < np.mean(naive_abs2_avg)

    assert result.n_frames == n_frames
    assert np.all(result.real_err >= 0) and np.all(np.isfinite(result.real_err))
    assert np.all(result.imag_err >= 0) and np.all(np.isfinite(result.imag_err))
    assert np.all(result.phase_err >= 0) and np.all(np.isfinite(result.phase_err))
    assert np.all(result.abs2_err >= 0) and np.all(np.isfinite(result.abs2_err))


# ── Windows in physical units ─────────────────────────────────────────────────

from sfg_app2.processing.pr_sfg.windows import WindowSpec, build_window
from sfg_app2.processing.pr_sfg.steps import (
    AveragedData, step_bg_smooth, step_fft_filter, fft_time_axis,
)


def test_build_window_snaps_physical_values_to_the_nearest_point():
    axis = np.linspace(0.0, 10.0, 101)          # 0.1 per point
    # 2.04 -> index 20, 2.96 -> index 30 (exclusive bounds, like the old
    # point-based Box-Car)
    w = build_window(axis, WindowSpec(1, start=2.04, end=2.96))
    np.testing.assert_array_equal(np.flatnonzero(w), np.arange(21, 30))


def test_build_window_none_start_end_span_the_whole_axis():
    axis = np.linspace(780.0, 800.0, 200)
    w = build_window(axis, WindowSpec(1, start=None, end=None))
    np.testing.assert_array_equal(w, 1.0)


def test_build_window_is_independent_of_axis_direction():
    axis = np.linspace(780.0, 800.0, 200)
    spec = WindowSpec(4, 782.0, 798.0, 1.0, 0.0, 789.0, 791.0, 0.5, 0.2)
    np.testing.assert_allclose(build_window(axis[::-1], spec),
                               build_window(axis, spec)[::-1])


def test_zero_width_taper_is_a_hard_edge():
    axis = np.linspace(0.0, 10.0, 101)
    w = build_window(axis, WindowSpec(3, 2.0, 8.0, hg_left=0.0, hg_right=0.0))
    assert np.all(np.isfinite(w))
    assert set(np.unique(w)) == {0.0, 1.0}


def test_double_hg_matches_the_point_based_shape():
    """Type 3 on an axis in "points" reproduces the old index formula."""
    n, c = 300, 150
    axis = np.arange(n) - c
    w = build_window(axis, WindowSpec(3, 30, 110, 10, 12))
    s, e, hg1, hg2 = c + 30, c + 110, 10, 12
    expected = np.zeros(n)
    for i in range(n):
        if s < i <= s + hg1:
            expected[i] = 0.54 + 0.46 * np.cos(np.pi * (i - (s + hg1)) / hg1)
        elif s + hg1 < i <= e - hg2:
            expected[i] = 1.0
        elif e - hg2 < i <= e:
            expected[i] = 0.54 + 0.46 * np.cos(np.pi * ((e - hg2) - i) / hg2)
    np.testing.assert_allclose(w, expected)


def test_window_spec_round_trips_through_a_dict():
    spec = WindowSpec(2, None, 3.5, 0.3, 0.0)
    assert WindowSpec.from_dict(spec.to_dict()) == spec
    assert PRSFGConfig(fft_window=spec.to_dict()).fft_window == spec


# ── nm until after background subtraction ─────────────────────────────────────

_WL = np.linspace(787.27, 799.86, 400)          # ~3000..2800 cm^-1 at 1030.7 nm


def _averaged(n_frames=2):
    fringes = 1000 * (1 + 0.3 * np.cos(2 * np.pi * (_WL - _WL[0]) / 0.35))
    frames = [fringes * (1 + 0.01 * k) for k in range(n_frames)]
    return AveragedData(
        wavelength=_WL, sig_frames=frames, sig_avg=np.mean(frames, axis=0),
        bg_avg=np.full(_WL.size, 50.0), ref_avg=2 * fringes,
        ref_bg_avg=np.full(_WL.size, 60.0), n_sig_frames=n_frames,
    )


def test_bg_step_subtracts_in_nm_then_windows_a_uniform_wavenumber_grid():
    cfg = PRSFGConfig(pre_window=WindowSpec(1, start=790.0, end=797.0))
    out = step_bg_smooth(_averaged(), cfg)

    # subtraction on the native nm grid
    np.testing.assert_array_equal(out.wavelength, _WL)
    np.testing.assert_allclose(out.sig_delta, _averaged().sig_avg - 50.0)
    # uniform, descending wavenumber grid for the FFT
    steps = np.diff(out.wavenumber)
    assert np.all(steps < 0) and np.allclose(steps, steps[0])
    np.testing.assert_allclose(
        out.wavelength_grid, 1e7 / (out.wavenumber + 1e7 / cfg.upconversion_wavelength))
    # window positions are in nm
    outside = (out.wavelength_grid < 789.9) | (out.wavelength_grid > 797.1)
    inside = (out.wavelength_grid > 790.1) & (out.wavelength_grid < 796.9)
    assert np.all(out.sig_delta_windowed[outside] == 0.0)
    assert np.all(out.window[inside] == 1.0)
    assert len(out.sig_frames_delta_windowed) == 2


def test_bg_step_offset_is_resolved_against_wavelength():
    cfg = PRSFGConfig(bg_offset=[1.0, -790.0])     # 0 at 790 nm, slope 1/nm
    out = step_bg_smooth(_averaged(), cfg)
    np.testing.assert_allclose(out.bg_sm, 50.0 + (_WL - 790.0))


def test_fft_time_axis_is_aligned_with_the_fft_bins():
    wn = np.linspace(3000.0, 2800.0, 400)
    t = fft_time_axis(wn)
    assert t[200] == 0.0
    d_sigma = 200.0 / 399
    np.testing.assert_allclose(np.diff(t), 1 / (400 * d_sigma * 2.99792458e10))


def test_fft_mask_positions_are_in_ps():
    cfg = PRSFGConfig(fft_window=WindowSpec(1, start=3.0, end=9.0))
    fft = step_fft_filter(step_bg_smooth(_averaged(), cfg), cfg)
    t_ps = fft.time_axis * 1e12
    dt = t_ps[1] - t_ps[0]
    passband = t_ps[fft.fft_mask > 0]
    assert abs(passband[0] - 3.0) <= 1.5 * dt
    assert abs(passband[-1] - 9.0) <= 1.5 * dt


def test_per_frame_ffts_average_to_the_averaged_delta():
    """Linearity survives the nm -> wavenumber move: the frames' windowed
    deltas still average to the averaged signal's windowed delta."""
    out = step_bg_smooth(_averaged(n_frames=3), PRSFGConfig())
    np.testing.assert_allclose(np.mean(out.sig_frames_delta_windowed, axis=0),
                               out.sig_delta_windowed, rtol=1e-10, atol=1e-8)


# ── Provenance: windows carry their units ─────────────────────────────────────

def _header_provenance(tmp_path, lines):
    from sfg_app2.processing import provenance
    path = tmp_path / "pr.csv"
    path.write_text("\n".join(["# Type: phase_resolved", *lines])
                    + "\nWavenumber,Intensity\n1,2\n", encoding="utf-8")
    return provenance.parse_export_header(path)[1]


def test_pr_windows_round_trip_through_the_header_with_units(tmp_path):
    from sfg_app2.processing import provenance
    from sfg_app2.app.dialogs.processing_params_dialog import _phase_resolved_rows
    cfg = PRSFGConfig(pre_window=WindowSpec(3, None, 797.5, 1.0, 0.5))
    lines = provenance.format_phase_resolved_provenance({
        "pre_window": cfg.pre_window.to_dict(), "fft_filter": cfg.fft_window.to_dict(),
    })
    assert any(l.startswith("# Pre-FFT window end_nm:") and l.endswith("797.5") for l in lines)
    assert any(l.startswith("# FFT start_ps:") for l in lines)

    prov = _header_provenance(tmp_path, lines)
    assert WindowSpec.from_dict(prov["pre_window"]) == cfg.pre_window
    assert WindowSpec.from_dict(prov["fft_filter"]) == cfg.fft_window

    rows = dict(_phase_resolved_rows(prov))
    assert rows["Pre-FFT window — start (nm)"] == "data edge"
    assert rows["FFT — end (ps)"] == "3.6"


def test_legacy_point_based_header_still_reads(tmp_path):
    from sfg_app2.app.dialogs.processing_params_dialog import _phase_resolved_rows
    prov = _header_provenance(tmp_path, [
        "# BG subtraction edge_left_pts:       15",
        "# FFT window_type:                    3",
        "# FFT start_pts:                      30",
        "# FFT end_pts:                        110",
    ])
    assert prov["fft_filter"]["fft_start"] == "30"
    rows = dict(_phase_resolved_rows(prov))
    assert rows["FFT — start (pts)"] == "30"
    assert rows["BG subtraction — edge left (pts)"] == "15"
