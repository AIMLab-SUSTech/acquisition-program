"""Pure geometry helpers for the v1.4.33 uniform-range protected fly raster."""
from __future__ import annotations

import math


def uniform_fast_geometry(fast_range_mm: float, speed_mm_s: float, accel_mm_s2: float, guard_mm: float) -> dict:
    """Return actual travel and timing for one uniform-range fast-axis line.

    The user range is the constant-speed imaging segment.  Acceleration
    distance v^2/(2a) and guard distance are added symmetrically on both ends.
    """
    fast_range = float(fast_range_mm)
    speed = float(speed_mm_s)
    accel = float(accel_mm_s2)
    guard = float(guard_mm)
    if not all(math.isfinite(x) for x in (fast_range, speed, accel, guard)):
        raise ValueError("fast geometry values must be finite")
    if fast_range <= 0 or speed <= 0 or accel <= 0 or guard < 0:
        raise ValueError("fast_range/speed/accel must be >0 and guard >=0")
    d_acc = speed * speed / (2.0 * accel)
    travel = fast_range + 2.0 * (d_acc + guard)
    t_acc = speed / accel
    t_guard = guard / speed
    t_uniform = fast_range / speed
    line_time = 2.0 * (t_acc + t_guard) + t_uniform
    return {
        "fast_range_mm": fast_range,
        "speed_mm_s": speed,
        "accel_mm_s2": accel,
        "guard_mm": guard,
        "accel_distance_mm": d_acc,
        "travel_mm": travel,
        "line_seconds": line_time,
        "uniform_start_mm": -(fast_range / 2.0),
        "uniform_end_mm": fast_range / 2.0,
        "start_mm": -(travel / 2.0),
        "end_mm": travel / 2.0,
    }


def slow_axis_grid(step_mm: float, steps: int) -> dict:
    """Slow-axis positions from step+count; lines = steps+1, span = step*steps."""
    step = float(step_mm)
    n_steps = int(steps)
    if not math.isfinite(step) or step <= 0:
        raise ValueError("slow step must be finite > 0")
    if n_steps < 1:
        raise ValueError("slow steps must be >= 1")
    span = step * n_steps
    positions = [-span / 2.0 + k * step for k in range(n_steps + 1)]
    return {
        "step_mm": step,
        "steps": n_steps,
        "lines": n_steps + 1,
        "span_mm": span,
        "start_mm": -span / 2.0,
        "end_mm": span / 2.0,
        "positions_mm": positions,
    }


def check_axis_travel(origin_mm: float, half_span_mm: float, low_mm: float, high_mm: float, tol: float = 1e-4):
    """Validate symmetric travel about origin against inclusive soft limits.

    Returns (ok, message).  ``half_span`` may be negative for malformed input.
    """
    origin = float(origin_mm)
    half = float(half_span_mm)
    lo = float(low_mm)
    hi = float(high_mm)
    if not all(math.isfinite(x) for x in (origin, half, lo, hi)):
        return False, "non-finite limit geometry"
    if half < 0:
        return False, "negative half span"
    lower, upper = origin - half, origin + half
    if lower < lo - tol or upper > hi + tol:
        return False, (
            f"travel [{lower:.6f}, {upper:.6f}] mm exceeds soft limits "
            f"[{lo:.6f}, {hi:.6f}] mm"
        )
    return True, ""
