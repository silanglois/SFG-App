"""Window functions for the PR-SFG pipeline.

One window family serves both places a window is applied:

- the pre-FFT window, applied to the background-subtracted delta on the
  uniform wavenumber grid, with positions given in **nm**;
- the FFT mask, applied in the time domain, with positions given in
  **ps**.

A `WindowSpec` holds positions/widths in the units of whatever axis it
is built against; `build_window()` snaps each boundary to the nearest
point of that axis and then builds the window in index space.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np


WINDOW_TYPE_NAMES = {
    1: "Box-Car",
    2: "Box-Car + HG",
    3: "Double HG",
    4: "Masking HG",
}

# which WindowSpec fields each window type actually reads
WINDOW_TYPE_FIELDS = {
    1: {"start", "end"},
    2: {"start", "end", "hg_left"},
    3: {"start", "end", "hg_left", "hg_right"},
    4: {"start", "end", "hg_left",
        "mask_start", "mask_end", "mask_transition", "mask_factor"},
}


@dataclass
class WindowSpec:
    """Window geometry in the units of the axis it is applied to.

    `start`/`end` of None mean "the edge of the axis". `hg_left`/
    `hg_right`/`mask_transition` are widths; `mask_start`/`mask_end` are
    absolute positions. "Left" is the low-value end of the axis.

    Window types:
        1: Box-Car — hard edges
        2: Box-Car + left Happ-Genzel — soft left edge
        3: Double Happ-Genzel — soft both edges
        4: Masking Happ-Genzel — type 2 plus an attenuated region
    """
    window_type: int = 3
    start: float | None = None
    end: float | None = None
    hg_left: float = 0.0
    hg_right: float = 0.0
    mask_start: float = 0.0
    mask_end: float = 0.0
    mask_transition: float = 0.0
    mask_factor: float = 0.08

    def __post_init__(self):
        self.window_type = int(self.window_type)
        if self.window_type not in WINDOW_TYPE_NAMES:
            raise ValueError(
                f"Unknown window_type {self.window_type}. Must be 1–4."
            )
        self.start = None if self.start is None else float(self.start)
        self.end = None if self.end is None else float(self.end)
        for name in ("hg_left", "hg_right", "mask_start", "mask_end",
                     "mask_transition", "mask_factor"):
            setattr(self, name, float(getattr(self, name)))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value) -> "WindowSpec":
        if isinstance(value, WindowSpec):
            return WindowSpec(**value.to_dict())
        if not value:
            return cls()
        known = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in dict(value).items() if k in known})


def _nearest_index(axis: np.ndarray, value: float) -> int:
    return int(np.argmin(np.abs(axis - value)))


def _hg(x: np.ndarray | float) -> np.ndarray | float:
    """Happ-Genzel taper value for a phase x in radians."""
    return 0.54 + 0.46 * np.cos(x)


def _window_from_indices(
    n: int, window_type: int,
    s: int, e: int, hg1: int, hg2: int,
    lx_st: int = 0, lx_ed: int = 0, lmask: int = 0, lfact: float = 0.0,
) -> np.ndarray:
    """Index-space window. `s`/`e` are the (exclusive) start/end indices
    of the passband, `hg1`/`hg2` the left/right taper lengths in points,
    `lx_st`/`lx_ed`/`lmask` the mask region and its taper (type 4).

    A taper of 0 points is simply a hard edge -- its index range is
    empty, so the division never happens.
    """
    w = np.zeros(n, dtype=np.float64)
    hg1, hg2, lmask = max(hg1, 0), max(hg2, 0), max(lmask, 0)

    if window_type == 1:
        for i in range(n):
            if s < i < e:
                w[i] = 1.0

    elif window_type == 2:
        for i in range(n):
            if i <= s:
                w[i] = 0.0
            elif s < i <= s + hg1:
                w[i] = _hg(np.pi * (i - (s + hg1)) / hg1)
            elif s + hg1 < i <= e:
                w[i] = 1.0

    elif window_type == 3:
        for i in range(n):
            if i <= s:
                w[i] = 0.0
            elif s < i <= s + hg1:
                w[i] = _hg(np.pi * (i - (s + hg1)) / hg1)
            elif s + hg1 < i <= e - hg2:
                w[i] = 1.0
            elif e - hg2 < i <= e:
                w[i] = _hg(np.pi * ((e - hg2) - i) / hg2)

    elif window_type == 4:
        for i in range(n):
            if i <= s:
                w[i] = 0.0
            elif s < i <= s + hg1:
                w[i] = _hg(np.pi * (i - (s + hg1)) / hg1)
            elif s + hg1 < i <= lx_st - lmask:
                w[i] = 1.0
            elif lx_st - lmask < i <= lx_st:
                w[i] = _hg(np.pi * (i - (lx_st + lmask)) / lmask)
            elif lx_st < i <= lx_ed:
                w[i] = lfact
            elif lx_ed < i <= lx_ed + lmask:
                w[i] = _hg(np.pi * ((lx_ed + lmask) - i) / lmask)
            elif lx_ed + lmask < i <= e:
                w[i] = 1.0
    else:
        raise ValueError(f"Unknown window_type {window_type}. Must be 1–4.")

    return w


def build_window(axis: np.ndarray, spec: WindowSpec) -> np.ndarray:
    """Window weights for every point of `axis`, from a spec given in
    the axis's own units. Every boundary is snapped to the nearest axis
    point; taper lengths are the point distance between their snapped
    ends. A descending axis is handled by building on the reversed axis.
    """
    axis = np.asarray(axis, dtype=np.float64)
    n = len(axis)
    if n == 0:
        return np.zeros(0)
    if n > 1 and axis[0] > axis[-1]:
        return build_window(axis[::-1], spec)[::-1].copy()

    idx = lambda v: _nearest_index(axis, v)

    # None = the data edge: the passband reaches the first/last point
    # (s/e are exclusive bounds, hence -1 and n).
    start_val = axis[0] if spec.start is None else spec.start
    end_val = axis[-1] if spec.end is None else spec.end
    if end_val < start_val:
        start_val, end_val = end_val, start_val
    s = -1 if spec.start is None else idx(start_val)
    e = n if spec.end is None else idx(end_val)
    first = max(s, 0)
    last = min(e, n - 1)

    hg1 = idx(start_val + abs(spec.hg_left)) - first if spec.hg_left else 0
    hg2 = last - idx(end_val - abs(spec.hg_right)) if spec.hg_right else 0
    if spec.start is None and hg1:
        hg1 += 1   # the taper starts one (virtual) point before index 0
    if spec.end is None and hg2:
        hg2 += 1

    lx_st = lx_ed = lmask = 0
    if spec.window_type == 4:
        ms_val, me_val = sorted((spec.mask_start, spec.mask_end))
        lx_st = idx(ms_val)
        lx_ed = idx(me_val)
        if spec.mask_transition:
            lmask = lx_st - idx(ms_val - abs(spec.mask_transition))

    return _window_from_indices(
        n, spec.window_type, s, e, hg1, hg2,
        lx_st, lx_ed, lmask, spec.mask_factor,
    )
