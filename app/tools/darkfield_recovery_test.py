"""Dark-field zero and recovery repeatability entry (prepared, not field-run).

Two explicitly different experiments are supported via ``--mode``:

* ``power_zero`` (default): after initial full off/zero confirmation and a
  same-config initial dark baseline, the laser stays enabled; each cycle
  ramps power up normally (2 s per step), captures bright, ramps down
  normally to 0%, and captures dark while power is zero and the laser is
  still enabled.  This is the dark-field power-zero/recovery experiment.
* ``full_off_restart``: after the same initial full-off dark baseline, each
  cycle starts from a confirmed full laser-off, turns the laser on at 0%,
  obtains a fresh post-on 0% readback, ramps up, captures bright, ramps
  down, commands full off (zero request and laser_off) and requires both
  confirmations and a fresh off, then captures dark with the laser fully
  off.  This is the full-off/restart experiment.

Evaluation includes per-cycle dark drift vs the initial full-off baseline,
dark local-high/abnormal bright-spot excess, bright net-signal repeatability,
and at least three cycles for repeatability.  Thresholds are provisional
until measured with the real baseline statistics.

Hardware is touched only with BOTH ``--execute`` and ``--allow-laser-on``.
Total duration budget and continuous-on authorization are separate; preflight
checks reserve cleanup (zero + off + confirmation) time before ramp/capture/
wait operations.  If any on/off state confirmation is missing, actual laser-on
duration is explicitly reported as unknown.  No images are saved; camera
darkness is never accepted as proof of laser off.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from laser_camera_field_common import (  # noqa: E402
    Deadline,
    MIN_REPEAT_CYCLES,
    OnTimeGuard,
    assess_actual_on_duration,
    capture_for,
    configure_camera,
    independent_off,
    laser_on_with_fresh_zero,
    monotonic_ns,
    parse_ramp_levels,
    phase_summary,
    power_readback_confirms,
    power_transaction_summary,
    ramp_down_levels,
    ramp_up_levels,
    require_finite,
    require_new_output_dir,
    require_operation_window,
    validate_ramp_ladder,
    write_frames_csv,
    write_json,
)
from laser_timing import cleanup_budget_breakdown

DEFAULTS = {
    "mode": "power_zero",
    "power": None,
    "cycles": 3,
    "ramp_levels": "0,30,50,80,100",
    "ramp_dwell_s": 2.0,
    "initial_dark_s": 0.5,
    "dark_s": 0.5,
    "bright_s": 1.0,
    "settle_s": 0.5,
    "max_total_s": 180.0,
    "max_on_s": None,
    "min_bright_contrast": 50.0,
    "max_bright_rel_range": 0.20,
    "max_dark_rel_range": 0.20,
    "max_dark_drift": 50.0,
    "max_dark_local_high_excess": 50.0,
    "max_dark_bright_spot_excess": 0.0,
    "max_bright_net_rel_range": 0.20,
    "min_repeat_cycles": 3,
    "shutter": "Rolling",
    "exposure_ms": 1.0,
    "period_ms": 40.0,
    "width": 1024,
    "height": 1024,
    "offset_x": 2,
    "offset_y": 82,
}

# Cleanup budget is derived from the controller's retry/confirmation parameters
# plus explicit serial/scheduling/capture-read allowances.  It is used for the
# initial off, full-off cycles, final cleanup and every preflight reserve.
CLEANUP_TIMING = cleanup_budget_breakdown()
CLEANUP_RESERVE_S = CLEANUP_TIMING["total_s"]

BUDGET = {
    "camera_setup": 3.0,
    "laser_connect": 2.0,
    "initial_off": CLEANUP_RESERVE_S,
    "laser_on": 3.5,
    "fresh_zero_readback": 1.0,
    "power_step": 1.0,
    "full_off": CLEANUP_RESERVE_S,
    "final_cleanup": CLEANUP_RESERVE_S,
}


def planned_seconds(args) -> float:
    ladder = parse_ramp_levels(args.ramp_levels)
    up = ramp_up_levels(args.power, ladder)
    down = ramp_down_levels(args.power, ladder)
    base = (
        BUDGET["camera_setup"]
        + BUDGET["laser_connect"]
        + BUDGET["initial_off"]
        + float(args.settle_s)
        + float(args.initial_dark_s)
        + BUDGET["final_cleanup"]
    )
    step_up = len(up) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    step_down = len(down) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    if args.mode == "power_zero":
        base += (
            BUDGET["laser_on"]
            + BUDGET["fresh_zero_readback"]
            + float(args.ramp_dwell_s)
        )
        per_cycle = (
            step_up
            + float(args.settle_s)
            + float(args.bright_s)
            + step_down
            + float(args.settle_s)
            + float(args.dark_s)
        )
    else:
        per_cycle = (
            BUDGET["laser_on"]
            + BUDGET["fresh_zero_readback"]
            + float(args.ramp_dwell_s)
            + step_up
            + float(args.settle_s)
            + float(args.bright_s)
            + step_down
            + float(args.settle_s)  # settle before the full-off command
            + BUDGET["full_off"]
            + float(args.settle_s)  # capture_phase settle before dark
            + float(args.dark_s)
        )
    return base + float(args.cycles) * per_cycle


def planned_on_seconds(args) -> float:
    """Conservative continuous-on estimate; total budget is a separate limit."""
    ladder = parse_ramp_levels(args.ramp_levels)
    up = ramp_up_levels(args.power, ladder)
    down = ramp_down_levels(args.power, ladder)
    step_up = len(up) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    step_down = len(down) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    if args.mode == "power_zero":
        per_cycle = (
            step_up
            + float(args.settle_s)
            + float(args.bright_s)
            + step_down
            + float(args.settle_s)
            + float(args.dark_s)
        )
        return (
            BUDGET["laser_on"]
            + BUDGET["fresh_zero_readback"]
            + float(args.ramp_dwell_s)
            + float(args.cycles) * per_cycle
            + BUDGET["final_cleanup"]
        )
    per_cycle = (
        BUDGET["laser_on"]
        + BUDGET["fresh_zero_readback"]
        + float(args.ramp_dwell_s)
        + step_up
        + float(args.settle_s)
        + float(args.bright_s)
        + step_down
        + float(args.settle_s)
        + BUDGET["full_off"]
    )
    return per_cycle


def spread(values):
    if not values:
        return None
    lo, hi = min(values), max(values)
    avg = sum(values) / len(values)
    rr = 0.0 if hi == lo else (None if avg == 0 else (hi - lo) / avg)
    return {
        "count": len(values),
        "min": round(float(lo), 3),
        "max": round(float(hi), 3),
        "avg": round(float(avg), 3),
        "range": round(float(hi - lo), 3),
        "relative_range": (None if rr is None else round(float(rr), 6)),
    }


def checkout_power_step(lc, percent: int, deadline: Deadline, label: str):
    """Set one normal ramp level and require its own readback confirmation."""
    deadline.check(f"before power step {label}")
    requested_ns = monotonic_ns()
    error = None
    try:
        lc.set_power(percent)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    returned_ns = monotonic_ns()
    confirmed = False
    if error is None:
        confirmed = power_readback_confirms(lc, percent)
    try:
        tx = power_transaction_summary(getattr(lc, "last_power_transaction", None))
    except Exception as exc:  # noqa: BLE001
        tx = {"serialization_error": f"{type(exc).__name__}: {exc}"}
    record = {
        "label": label,
        "requested": int(percent),
        "requested_ns": requested_ns,
        "returned_ns": returned_ns,
        "confirmed": bool(confirmed),
        "error": error,
        "power": getattr(lc, "power", None),
        "power_requested": getattr(lc, "power_requested", None),
        "power_query_valid": bool(getattr(lc, "power_query_valid", False)),
        "transaction": tx,
    }
    deadline.check(f"after power step {label}")
    return record


def command_on(lc, deadline: Deadline, label: str):
    """Compatibility wrapper: ON, confirm state, then require fresh 0% readback."""
    return laser_on_with_fresh_zero(lc, deadline, label)


def ramp_to(lc, target, ladder, dwell_s, deadline, records, direction: str, cycle: int,
            on_guard: OnTimeGuard | None = None,
            cleanup_reserve_s: float = CLEANUP_RESERVE_S):
    levels = ramp_up_levels(target, ladder) if direction == "up" else ramp_down_levels(target, ladder)
    for level in levels:
        label = f"cycle_{cycle}_{direction}_{level}pct"
        require_operation_window(
            deadline, on_guard, BUDGET["power_step"] + float(dwell_s),
            f"before {label}", cleanup_reserve_s=cleanup_reserve_s,
        )
        if on_guard is not None:
            on_guard.check(f"before {label}")
        record = checkout_power_step(lc, level, deadline, label)
        records.append(record)
        if not record["confirmed"]:
            raise RuntimeError(
                f"{label} readback not confirmed: power={record['power']} "
                f"requested={record['power_requested']} "
                f"valid={record['power_query_valid']} error={record['error']}"
            )
        require_operation_window(
            deadline, on_guard, float(dwell_s), f"dwell {label}",
            cleanup_reserve_s=cleanup_reserve_s,
        )
        if on_guard is not None:
            on_guard.check(f"after {label}")
        deadline.sleep(float(dwell_s), f"dwell {label}")
        if on_guard is not None:
            on_guard.check(f"after dwell {label}")


def capture_phase(camera, deadline, phase, seconds, settle_s, rows,
                  on_guard: OnTimeGuard | None = None,
                  cleanup_reserve_s: float = CLEANUP_RESERVE_S):
    # Verify the complete settle+capture window AND the cleanup reserve before
    # the first wait.  An insufficient remainder aborts into shutdown; it must
    # not shorten the 2 s dwell or capture window.
    require_operation_window(
        deadline, on_guard, float(settle_s) + float(seconds),
        f"before settle {phase}", cleanup_reserve_s=cleanup_reserve_s,
    )
    deadline.sleep(float(settle_s), f"settle before {phase}")
    deadline.check(f"before capture {phase}")
    if on_guard is not None:
        on_guard.check(f"before capture {phase}")
    count = capture_for(
        camera, seconds, phase, rows, deadline, on_guard,
        cleanup_reserve_s=cleanup_reserve_s,
    )
    deadline.check(f"after capture {phase}")
    if on_guard is not None:
        on_guard.check(f"after capture {phase}")
    return count


def _optional_float(phase, key):
    if not isinstance(phase, dict):
        return None
    value = phase.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dark_local_high(phase):
    value = _optional_float(phase, "pixel_p99_max")
    if value is None:
        value = _optional_float(phase, "pixel_max")
    return value


def _dark_bright_spot_count(phase):
    value = _optional_float(phase, "count_ge_1000_max")
    if value is None:
        value = _optional_float(phase, "count_ge_1000_avg")
    return value


def evaluate_cycles(cycle_meta, phases, args):
    baseline = phases.get("initial_dark_0pct")
    baseline_mean = _optional_float(baseline, "mean_avg")
    baseline_local_high = _dark_local_high(baseline)
    baseline_bright_spots = _dark_bright_spot_count(baseline)
    min_repeat = max(
        MIN_REPEAT_CYCLES,
        int(getattr(args, "min_repeat_cycles", MIN_REPEAT_CYCLES)),
    )
    cycle_metrics = []
    for meta in cycle_meta:
        b = phases.get(meta["bright_phase"])
        d = phases.get(meta["dark_phase"])
        if b and d:
            bright_mean = _optional_float(b, "mean_avg")
            dark_mean = _optional_float(d, "mean_avg")
            contrast = (
                None if bright_mean is None or dark_mean is None
                else bright_mean - dark_mean
            )
            dark_drift = (
                None if baseline_mean is None or dark_mean is None
                else dark_mean - baseline_mean
            )
            dark_local = _dark_local_high(d)
            dark_local_excess = (
                None
                if dark_local is None or baseline_local_high is None
                else dark_local - baseline_local_high
            )
            dark_spots = _dark_bright_spot_count(d)
            dark_spot_excess = (
                None
                if dark_spots is None or baseline_bright_spots is None
                else dark_spots - baseline_bright_spots
            )
            net_signal = contrast
            cycle_metrics.append({
                "cycle": meta["cycle"],
                "bright_phase": meta["bright_phase"],
                "dark_phase": meta["dark_phase"],
                "bright_frames": b.get("frames"),
                "dark_frames": d.get("frames"),
                "bright_mean": bright_mean,
                "dark_mean": dark_mean,
                "bright_pixel_max": b.get("pixel_max"),
                "dark_pixel_max": d.get("pixel_max"),
                "bright_minus_dark_mean": None if net_signal is None else round(net_signal, 3),
                "bright_response_ok": bool(
                    contrast is not None
                    and contrast >= float(args.min_bright_contrast)
                ),
                "dark_baseline_reference_mean": baseline_mean,
                "dark_baseline_drift": None if dark_drift is None else round(dark_drift, 3),
                "dark_baseline_drift_abs": abs(dark_drift) if dark_drift is not None else None,
                "dark_baseline_drift_ok": bool(
                    dark_drift is not None
                    and abs(dark_drift) <= float(args.max_dark_drift)
                ),
                "dark_baseline_local_high": baseline_local_high,
                "dark_local_high": dark_local,
                "dark_local_high_excess": (
                    None if dark_local_excess is None else round(dark_local_excess, 3)
                ),
                "dark_local_high_ok": bool(
                    dark_local_excess is not None
                    and dark_local_excess <= float(args.max_dark_local_high_excess)
                ),
                "dark_baseline_bright_spot_count": baseline_bright_spots,
                "dark_bright_spot_count": dark_spots,
                "dark_bright_spot_excess": (
                    None if dark_spot_excess is None else round(dark_spot_excess, 3)
                ),
                "dark_abnormal_bright_spots_ok": bool(
                    dark_spot_excess is not None
                    and dark_spot_excess <= float(args.max_dark_bright_spot_excess)
                ),
            })
        else:
            cycle_metrics.append({
                "cycle": meta["cycle"],
                "bright_phase": meta["bright_phase"],
                "dark_phase": meta["dark_phase"],
                "bright_frames": None if b is None else b.get("frames"),
                "dark_frames": None if d is None else d.get("frames"),
                "bright_response_ok": False,
                "dark_baseline_drift_ok": False,
                "dark_local_high_ok": False,
                "dark_abnormal_bright_spots_ok": False,
                "missing_phase": True,
            })
    bright_means = [
        m["bright_mean"] for m in cycle_metrics if m.get("bright_mean") is not None
    ]
    dark_means = [
        m["dark_mean"] for m in cycle_metrics if m.get("dark_mean") is not None
    ]
    net_means = [
        m["bright_minus_dark_mean"] for m in cycle_metrics
        if m.get("bright_minus_dark_mean") is not None
    ]
    bright_spread = spread(bright_means)
    dark_spread = spread(dark_means)
    net_spread = spread(net_means)
    cycle_count_ok = bool(len(cycle_meta) >= min_repeat)
    baseline_present_ok = baseline_mean is not None
    bright_repeat_ok = bool(
        cycle_count_ok
        and bright_spread
        and bright_spread["count"] == len(cycle_meta)
        and bright_spread["relative_range"] is not None
        and bright_spread["relative_range"] <= float(args.max_bright_rel_range)
    )
    dark_repeat_ok = bool(
        cycle_count_ok
        and dark_spread
        and dark_spread["count"] == len(cycle_meta)
        and dark_spread["relative_range"] is not None
        and dark_spread["relative_range"] <= float(args.max_dark_rel_range)
    )
    net_repeat_ok = bool(
        cycle_count_ok
        and net_spread
        and net_spread["count"] == len(cycle_meta)
        and net_spread["relative_range"] is not None
        and net_spread["relative_range"] <= float(args.max_bright_net_rel_range)
    )
    dark_drift_ok = bool(
        baseline_present_ok
        and cycle_metrics
        and all(m.get("dark_baseline_drift_ok") for m in cycle_metrics)
    )
    dark_local_ok = bool(
        baseline_local_high is not None
        and cycle_metrics
        and all(m.get("dark_local_high_ok") for m in cycle_metrics)
    )
    dark_spots_ok = bool(
        baseline_bright_spots is not None
        and cycle_metrics
        and all(m.get("dark_abnormal_bright_spots_ok") for m in cycle_metrics)
    )
    metrics = {
        "cycles": cycle_metrics,
        "all_bright_responses_ok": bool(
            cycle_metrics and all(m.get("bright_response_ok") for m in cycle_metrics)
        ),
        "bright_mean_spread": bright_spread,
        "dark_mean_spread": dark_spread,
        "bright_net_mean_spread": net_spread,
        "cycle_count_ok": cycle_count_ok,
        "baseline_present_ok": baseline_present_ok,
        "dark_baseline_drift_ok": dark_drift_ok,
        "dark_local_high_ok": dark_local_ok,
        "dark_abnormal_bright_spots_ok": dark_spots_ok,
        "bright_repeatability_ok": bright_repeat_ok,
        "dark_repeatability_ok": dark_repeat_ok,
        "bright_net_repeatability_ok": net_repeat_ok,
        "criteria": {
            "min_bright_contrast": float(args.min_bright_contrast),
            "max_bright_rel_range": float(args.max_bright_rel_range),
            "max_dark_rel_range": float(args.max_dark_rel_range),
            "max_dark_drift": float(args.max_dark_drift),
            "dark_baseline_phase": "initial_dark_0pct",
            "max_dark_local_high_excess": float(args.max_dark_local_high_excess),
            "max_dark_bright_spot_excess": float(args.max_dark_bright_spot_excess),
            "max_bright_net_rel_range": float(args.max_bright_net_rel_range),
            "min_repeat_cycles": min_repeat,
        },
    }
    metrics["all_metrics_ok"] = bool(
        metrics["all_bright_responses_ok"]
        and metrics["cycle_count_ok"]
        and metrics["baseline_present_ok"]
        and metrics["dark_baseline_drift_ok"]
        and metrics["dark_local_high_ok"]
        and metrics["dark_abnormal_bright_spots_ok"]
        and metrics["bright_repeatability_ok"]
        and metrics["dark_repeatability_ok"]
        and metrics["bright_net_repeatability_ok"]
    )
    return metrics


def main(argv=None, *, camera_factory=None, laser_factory=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--allow-laser-on", action="store_true",
                    help="explicit operator authorization for real laser emission")
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--power", type=float, required=True)
    ap.add_argument("--mode", choices=["power_zero", "full_off_restart"],
                    default=DEFAULTS["mode"])
    ap.add_argument("--cycles", type=int, default=DEFAULTS["cycles"])
    ap.add_argument("--min-repeat-cycles", type=int,
                    default=DEFAULTS["min_repeat_cycles"])
    ap.add_argument("--ramp-levels", default=DEFAULTS["ramp_levels"])
    ap.add_argument("--ramp-dwell-s", type=float, default=DEFAULTS["ramp_dwell_s"])
    ap.add_argument("--initial-dark-s", type=float, default=DEFAULTS["initial_dark_s"])
    ap.add_argument("--dark-s", type=float, default=DEFAULTS["dark_s"])
    ap.add_argument("--bright-s", "--on-s", dest="bright_s", type=float,
                    default=DEFAULTS["bright_s"])
    ap.add_argument("--settle-s", type=float, default=DEFAULTS["settle_s"])
    ap.add_argument("--max-total-s", type=float, default=DEFAULTS["max_total_s"])
    ap.add_argument("--max-on-s", type=float, default=DEFAULTS["max_on_s"],
                    help="separate continuous-on authorization; required for --execute")
    ap.add_argument("--min-bright-contrast", type=float,
                    default=DEFAULTS["min_bright_contrast"])
    ap.add_argument("--max-bright-rel-range", type=float,
                    default=DEFAULTS["max_bright_rel_range"])
    ap.add_argument("--max-dark-rel-range", type=float,
                    default=DEFAULTS["max_dark_rel_range"])
    ap.add_argument("--max-dark-drift", type=float,
                    default=DEFAULTS["max_dark_drift"])
    ap.add_argument("--max-dark-local-high-excess", type=float,
                    default=DEFAULTS["max_dark_local_high_excess"])
    ap.add_argument("--max-dark-bright-spot-excess", type=float,
                    default=DEFAULTS["max_dark_bright_spot_excess"])
    ap.add_argument("--max-bright-net-rel-range", type=float,
                    default=DEFAULTS["max_bright_net_rel_range"])
    ap.add_argument("--serial", default=None)
    ap.add_argument("--shutter", default=DEFAULTS["shutter"], choices=["Rolling", "Global"])
    ap.add_argument("--exposure-ms", type=float, default=DEFAULTS["exposure_ms"])
    ap.add_argument("--period-ms", type=float, default=DEFAULTS["period_ms"])
    ap.add_argument("--width", type=int, default=DEFAULTS["width"])
    ap.add_argument("--height", type=int, default=DEFAULTS["height"])
    ap.add_argument("--offset-x", type=int, default=DEFAULTS["offset_x"])
    ap.add_argument("--offset-y", type=int, default=DEFAULTS["offset_y"])
    ap.add_argument("--cooling", action="store_true")
    args = ap.parse_args(argv)

    try:
        require_finite("--power", args.power, minimum=0.0,
                       maximum=100.0, allow_minimum=False)
        for name in ("ramp_dwell_s", "initial_dark_s", "dark_s", "bright_s",
                     "settle_s", "max_total_s", "exposure_ms", "period_ms"):
            require_finite(f"--{name.replace('_','-')}", getattr(args, name),
                           minimum=0.0,
                           allow_minimum=(name not in ("max_total_s", "exposure_ms", "period_ms")))
        for name in ("min_bright_contrast", "max_bright_rel_range",
                     "max_dark_rel_range", "max_dark_drift",
                     "max_dark_local_high_excess", "max_dark_bright_spot_excess",
                     "max_bright_net_rel_range"):
            require_finite(f"--{name.replace('_','-')}", getattr(args, name),
                           minimum=0.0, allow_minimum=True)
        if args.max_on_s is not None:
            require_finite("--max-on-s", args.max_on_s, minimum=0.0,
                           allow_minimum=False)
    except ValueError as exc:
        ap.error(str(exc))
    if args.cycles < 1:
        ap.error("--cycles must be >= 1")
    if args.min_repeat_cycles < MIN_REPEAT_CYCLES:
        ap.error(f"--min-repeat-cycles must be >= {MIN_REPEAT_CYCLES}")
    if args.ramp_dwell_s < 2.0:
        ap.error("--ramp-dwell-s must be >= 2.0 for the approved field sequence")
    try:
        ladder = parse_ramp_levels(args.ramp_levels)
        validate_ramp_ladder(ladder, args.power)
    except ValueError as exc:
        ap.error(str(exc))
    planned = planned_seconds(args)
    planned_on = planned_on_seconds(args)
    if planned > args.max_total_s:
        ap.error(
            f"planned sequence {planned:.1f}s (serial+ramp+cleanup) exceeds "
            f"--max-total-s {args.max_total_s:.1f}s"
        )
    if args.max_on_s is not None and planned_on > args.max_on_s:
        ap.error(
            f"planned continuous laser-on {planned_on:.1f}s exceeds "
            f"--max-on-s {args.max_on_s:.1f}s"
        )

    if not args.execute:
        print("DRY-RUN: no hardware opened and no files written.")
        print("Mode:", args.mode)
        if args.mode == "power_zero":
            print("Would keep laser enabled at 0% between cycles; normal ramp up/down; "
                  "dark captured at power 0% with laser enabled.")
        else:
            print("Would perform confirmed full off then restart at 0% every cycle; "
                  "normal ramp up/down; dark captured with laser fully off.")
        print("Initial full-off dark baseline seconds:", args.initial_dark_s)
        print("Ramp up:", ramp_up_levels(args.power, ladder),
              "down:", ramp_down_levels(args.power, ladder),
              "dwell=%.1fs" % args.ramp_dwell_s)
        print("Planned conservative seconds incl. serial/ramp/cleanup: %.1f / %.1f"
              % (planned, args.max_total_s))
        print(
            "Cleanup reserve (derived): %.2fs = controller %.2f + serial %.2f "
            "+ scheduling %.2f + capture-read %.2f"
            % (
                CLEANUP_RESERVE_S,
                CLEANUP_TIMING["controller_wait_s"],
                CLEANUP_TIMING["serial_io_s"],
                CLEANUP_TIMING["scheduling_s"],
                CLEANUP_TIMING["capture_read_s"],
            )
        )
        print("Planned continuous-on seconds: %.1f; explicit --max-on-s: %s"
              % (planned_on, "not set (required for --execute)" if args.max_on_s is None
                 else "%.1fs" % args.max_on_s))
        print("NOTE: total budget is not laser-on authorization; --max-on-s is separate.")
        print("Settings:", {
            "port": args.port, "power": args.power, "cycles": args.cycles,
            "mode": args.mode, "out": args.out, "shutter": args.shutter,
            "exposure_ms": args.exposure_ms, "period_ms": args.period_ms,
            "width": args.width, "height": args.height,
            "offset_x": args.offset_x, "offset_y": args.offset_y,
            "dark_s": args.dark_s, "bright_s": args.bright_s,
            "settle_s": args.settle_s, "max_total_s": args.max_total_s,
            "min_bright_contrast": args.min_bright_contrast,
        })
        return 0
    if not args.allow_laser_on:
        print("REFUSED: --execute requires --allow-laser-on and operator supervision.",
              file=sys.stderr)
        return 2
    if args.max_on_s is None:
        ap.error("--execute requires an explicit --max-on-s separate from --max-total-s")

    out = require_new_output_dir(args.out)
    if camera_factory is None:
        from hardware.Andor.andor_camera import AndorCamera as camera_factory
    if laser_factory is None:
        from laser_controller import LaserController as laser_factory

    deadline = Deadline(args.max_total_s)
    on_guard = OnTimeGuard(args.max_on_s)
    camera = None
    laser = None
    rows = []
    summary = {
        "ok": False,
        "run_completed": False,
        "safety_ok": False,
        "experiment_valid": False,
        "error": None,
        "mode": args.mode,
        "events": {},
        "cycles": [],
        "phases": {},
        "checks": {},
        "settings": {
            "port": args.port, "power": args.power, "cycles": args.cycles,
            "mode": args.mode, "ramp_levels": ladder,
            "ramp_dwell_s": args.ramp_dwell_s, "initial_dark_s": args.initial_dark_s,
            "dark_s": args.dark_s, "bright_s": args.bright_s,
            "settle_s": args.settle_s, "shutter": args.shutter,
            "exposure_ms": args.exposure_ms, "period_ms": args.period_ms,
            "width": args.width, "height": args.height,
            "offset_x": args.offset_x, "offset_y": args.offset_y,
            "max_total_s": args.max_total_s, "max_on_s": args.max_on_s,
            "min_bright_contrast": args.min_bright_contrast,
            "max_bright_rel_range": args.max_bright_rel_range,
            "max_dark_rel_range": args.max_dark_rel_range,
            "max_dark_drift": args.max_dark_drift,
            "max_dark_local_high_excess": args.max_dark_local_high_excess,
            "max_dark_bright_spot_excess": args.max_dark_bright_spot_excess,
            "max_bright_net_rel_range": args.max_bright_net_rel_range,
            "min_repeat_cycles": args.min_repeat_cycles,
        },
        "planned_seconds": round(planned, 3),
        "planned_continuous_on_seconds": round(planned_on, 3),
        "max_on_s": args.max_on_s,
        "cleanup_reserve_s": CLEANUP_RESERVE_S,
        "cleanup_budget": CLEANUP_TIMING,
    }
    initial_off = None
    on_records = []
    ramp_records = []
    full_off_records = []
    cycle_meta = []
    final_cleanup = None
    cleanup_error = None
    sequence_error = None
    run_completed = False
    on_guard_error = None
    # Keep partial command diagnostics visible even if an early failure aborts
    # the sequence before the normal summary assembly below.
    summary["events"]["laser_on"] = on_records
    summary["events"]["ramp_steps"] = ramp_records
    try:
        deadline.check("before laser connect")
        laser = laser_factory()
        laser.connect(args.port)
        deadline.check("after laser connect")
        initial_off = independent_off(laser, "initial_off")
        summary["events"]["initial_off"] = initial_off
        deadline.check("after initial off")
        if not initial_off["both_confirmed"]:
            raise RuntimeError(
                "initial off/zero not both confirmed; refusing any laser-on sequence: "
                f"zero_error={initial_off.get('zero_error')} "
                f"off_error={initial_off.get('off_error')} "
                f"zero_confirmed={initial_off.get('zero_confirmed')} "
                f"off_confirmed={initial_off.get('off_confirmed')}"
            )

        camera = camera_factory(
            serial_number=args.serial,
            exposure_s=max(1e-6, args.exposure_ms / 1000.0),
            continuous_fps=25.0,
            cooling=bool(args.cooling),
        )
        summary["camera_config"] = configure_camera(
            camera, shutter=args.shutter, exposure_ms=args.exposure_ms,
            period_ms=args.period_ms, width=args.width, height=args.height,
            offset_x=args.offset_x, offset_y=args.offset_y, metadata=True,
        )
        camera.start_acquisition()
        # Same-config initial dark after initial off AND zero are confirmed,
        # before any laser-on command.  This is the baseline for drift checks
        # in both experiment modes.
        initial_dark_count = capture_phase(
            camera, deadline, "initial_dark_0pct", args.initial_dark_s,
            args.settle_s, rows,
        )
        summary["initial_dark_capture_count"] = initial_dark_count
        summary["events"]["initial_dark"] = {
            "phase": "initial_dark_0pct",
            "frames": initial_dark_count,
            "after_off_zero_confirmed": bool(
                initial_off and initial_off.get("both_confirmed")
            ),
            "seconds": args.initial_dark_s,
            "laser_off_expected": True,
        }
        # Approved order: laser ON at 0%, confirm, fresh 0% readback, then dwell/ramp.
        if args.mode == "power_zero":
            require_operation_window(
                deadline, None,
                BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
                "before initial laser_on", cleanup_reserve_s=CLEANUP_RESERVE_S,
            )
            on_guard.start("power_zero_continuous_on")
            on_guard.require(
                BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
                "before initial laser_on", reserve_s=CLEANUP_RESERVE_S,
            )
            on_record = command_on(laser, deadline, "laser_on_at_0pct_initial")
            on_records.append(on_record)
            on_guard.check("after initial laser_on/fresh_zero")
            if not on_record["confirmed"]:
                raise RuntimeError("laser_on at 0% not confirmed; refusing recovery cycle")
            if not on_record.get("power_zero_readback_confirmed"):
                raise RuntimeError(
                    "fresh post-on 0% readback not confirmed; refusing dwell/cycles: "
                    f"{on_record.get('fresh_zero')}"
                )
            require_operation_window(
                deadline, on_guard, float(args.ramp_dwell_s),
                "dwell at 0% initial", cleanup_reserve_s=CLEANUP_RESERVE_S,
            )
            deadline.sleep(args.ramp_dwell_s, "dwell at 0% initial")
            on_guard.check("after initial 0% dwell")
            for cycle in range(1, args.cycles + 1):
                deadline.check(f"cycle {cycle} entry")
                on_guard.check(f"cycle {cycle} entry")
                bright_phase = f"cycle_{cycle}_bright_{int(round(args.power))}pct"
                dark_phase = f"cycle_{cycle}_dark_0pct"
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "up", cycle, on_guard)
                bright_count = capture_phase(camera, deadline, bright_phase,
                                             args.bright_s, args.settle_s, rows, on_guard)
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "down", cycle, on_guard)
                dark_count = capture_phase(camera, deadline, dark_phase,
                                           args.dark_s, args.settle_s, rows, on_guard)
                cycle_meta.append({
                    "cycle": cycle, "bright_phase": bright_phase,
                    "dark_phase": dark_phase,
                    "bright_capture_count": bright_count,
                    "dark_capture_count": dark_count,
                    "experiment": "darkfield_while_laser_enabled_at_0pct",
                })
        else:
            current_off = initial_off
            for cycle in range(1, args.cycles + 1):
                deadline.check(f"cycle {cycle} entry")
                if not current_off["both_confirmed"]:
                    raise RuntimeError(f"cycle {cycle}: previous full off not both confirmed")
                require_operation_window(
                    deadline, None,
                    BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
                    f"before cycle {cycle} laser_on",
                    cleanup_reserve_s=CLEANUP_RESERVE_S,
                )
                on_guard.start(f"cycle_{cycle}_continuous_on")
                on_guard.require(
                    BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
                    f"before cycle {cycle} laser_on",
                    reserve_s=CLEANUP_RESERVE_S,
                )
                on_record = command_on(laser, deadline, f"cycle_{cycle}_laser_on_at_0pct")
                on_records.append(on_record)
                on_guard.check(f"cycle {cycle} after laser_on/fresh_zero")
                if not on_record["confirmed"]:
                    raise RuntimeError(f"cycle {cycle}: laser_on not confirmed; refusing ramp")
                if not on_record.get("power_zero_readback_confirmed"):
                    raise RuntimeError(
                        f"cycle {cycle}: fresh post-on 0% readback not confirmed; "
                        f"refusing dwell/ramp: {on_record.get('fresh_zero')}"
                    )
                require_operation_window(
                    deadline, on_guard, float(args.ramp_dwell_s),
                    f"cycle {cycle} dwell at 0%", cleanup_reserve_s=CLEANUP_RESERVE_S,
                )
                deadline.sleep(args.ramp_dwell_s, f"cycle {cycle} dwell at 0%")
                on_guard.check(f"cycle {cycle} after 0% dwell")
                bright_phase = f"cycle_{cycle}_bright_{int(round(args.power))}pct"
                dark_phase = f"cycle_{cycle}_dark_full_off"
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "up", cycle, on_guard)
                bright_count = capture_phase(camera, deadline, bright_phase,
                                             args.bright_s, args.settle_s, rows, on_guard)
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "down", cycle, on_guard)
                require_operation_window(
                    deadline, on_guard, float(args.settle_s),
                    f"cycle {cycle} settle before full off",
                    cleanup_reserve_s=CLEANUP_RESERVE_S,
                )
                deadline.sleep(args.settle_s, f"cycle {cycle} settle before full off")
                on_guard.check(f"cycle {cycle} before full off")
                cycle_off = independent_off(laser, f"cycle_{cycle}_full_off")
                full_off_records.append(cycle_off)
                summary["events"].setdefault("full_off_cycles", []).append(cycle_off)
                if cycle_off["off_confirmed"]:
                    on_guard.check(f"cycle {cycle} after full off")
                    on_guard.stop()
                deadline.check(f"after cycle {cycle} full off")
                if not cycle_off["both_confirmed"]:
                    raise RuntimeError(
                        f"cycle {cycle}: full off/zero not both confirmed; stopping immediately: "
                        f"zero_error={cycle_off.get('zero_error')} "
                        f"off_error={cycle_off.get('off_error')}"
                    )
                current_off = cycle_off
                dark_count = capture_phase(camera, deadline, dark_phase,
                                           args.dark_s, args.settle_s, rows)
                cycle_meta.append({
                    "cycle": cycle, "bright_phase": bright_phase,
                    "dark_phase": dark_phase,
                    "bright_capture_count": bright_count,
                    "dark_capture_count": dark_count,
                    "experiment": "full_laser_off_restart",
                    "full_off": cycle_off,
                })
        summary["events"]["laser_on"] = on_records
        summary["events"]["ramp_steps"] = ramp_records
        summary["phases"] = phase_summary(rows)
        summary["metrics"] = evaluate_cycles(cycle_meta, summary["phases"], args)
        summary["cycles"] = cycle_meta
        run_completed = True
    except Exception as exc:  # noqa: BLE001
        sequence_error = f"{type(exc).__name__}: {exc}"
        summary["error"] = sequence_error
        run_completed = False
    finally:
        if laser is not None:
            try:
                final_cleanup = independent_off(laser, "final_cleanup")
            except Exception as exc:  # noqa: BLE001
                cleanup_error = f"{type(exc).__name__}: {exc}"
            else:
                if not final_cleanup["both_confirmed"]:
                    cleanup_error = (
                        "final cleanup confirmation missing: "
                        f"zero={final_cleanup['zero_confirmed']} "
                        f"off={final_cleanup['off_confirmed']} "
                        f"zero_error={final_cleanup.get('zero_error')} "
                        f"off_error={final_cleanup.get('off_error')}"
                    )
            finally:
                try:
                    laser.close()
                except Exception as exc:  # noqa: BLE001
                    summary.setdefault("close_errors", []).append(
                        f"laser.close: {type(exc).__name__}: {exc}"
                    )
        summary["events"]["final_cleanup"] = final_cleanup
        if cleanup_error:
            summary["final_cleanup_error"] = cleanup_error
        if on_guard.active:
            try:
                on_guard.check("after final cleanup attempt")
            except Exception as exc:  # noqa: BLE001
                on_guard_error = f"{type(exc).__name__}: {exc}"
            try:
                on_guard.stop()
            except Exception as exc:  # noqa: BLE001
                summary.setdefault("on_guard_stop_errors", []).append(
                    f"{type(exc).__name__}: {exc}"
                )
        if camera is not None:
            try:
                camera.stop_acquisition()
            except Exception as exc:  # noqa: BLE001
                summary.setdefault("close_errors", []).append(
                    f"camera.stop_acquisition: {type(exc).__name__}: {exc}"
                )
            try:
                camera.close()
            except Exception as exc:  # noqa: BLE001
                summary.setdefault("close_errors", []).append(
                    f"camera.close: {type(exc).__name__}: {exc}"
                )

    deadline_exceeded = deadline.elapsed_s() > args.max_total_s
    on_time_snapshot = on_guard.snapshot()
    if not on_time_snapshot.get("within_limit") and not on_guard_error:
        on_guard_error = (
            f"max-on-s={args.max_on_s:g}s exceeded "
            f"(max_episode={on_time_snapshot.get('max_episode_s')}s)"
        )
    off_attempts = [
        rec for rec in [initial_off, *full_off_records, final_cleanup]
        if rec is not None
    ]
    duration_assessment = assess_actual_on_duration(
        on_time_snapshot, on_records, off_attempts,
        final_cleanup=final_cleanup,
        final_cleanup_required=bool(laser is not None),
    )
    on_time_snapshot.update(duration_assessment)
    safety_checks = {
        "initial_off_zero": bool(initial_off and initial_off.get("both_confirmed")),
        "laser_on": bool(on_records) and all(
            r.get("confirmed") and r.get("power_zero_readback_confirmed")
            for r in on_records
        ),
        "ramp_steps": bool(ramp_records) and all(r.get("confirmed") for r in ramp_records),
        "full_off_cycles": (
            True if args.mode != "full_off_restart"
            else (len(full_off_records) == args.cycles
                  and all(r.get("both_confirmed") for r in full_off_records))
        ),
        "final_cleanup": bool(final_cleanup and final_cleanup.get("both_confirmed")),
        "actual_on_duration_known": bool(
            duration_assessment["actual_laser_on_duration_known"]
        ),
        "within_deadline": not deadline_exceeded,
        "within_max_on": bool(
            on_time_snapshot.get("within_limit")
            and duration_assessment["actual_laser_on_duration_known"]
            and not on_guard_error
        ),
    }
    experiment_checks = {
        "run_completed": bool(run_completed),
        "no_sequence_error": not sequence_error,
        "no_cleanup_error": not cleanup_error,
        "no_close_errors": not summary.get("close_errors"),
        "all_cycles_evaluated": bool(
            summary.get("metrics")
            and len(summary["metrics"].get("cycles", [])) == args.cycles
        ),
        "baseline_present": bool(
            summary.get("metrics") and summary["metrics"].get("baseline_present_ok")
        ),
        "cycle_count": bool(
            summary.get("metrics") and summary["metrics"].get("cycle_count_ok")
        ),
        "bright_responses": bool(
            summary.get("metrics") and summary["metrics"].get("all_bright_responses_ok")
        ),
        "dark_baseline_drift": bool(
            summary.get("metrics") and summary["metrics"].get("dark_baseline_drift_ok")
        ),
        "dark_local_high": bool(
            summary.get("metrics") and summary["metrics"].get("dark_local_high_ok")
        ),
        "dark_abnormal_bright_spots": bool(
            summary.get("metrics")
            and summary["metrics"].get("dark_abnormal_bright_spots_ok")
        ),
        "bright_repeatability": bool(
            summary.get("metrics") and summary["metrics"].get("bright_repeatability_ok")
        ),
        "dark_repeatability": bool(
            summary.get("metrics") and summary["metrics"].get("dark_repeatability_ok")
        ),
        "bright_net_repeatability": bool(
            summary.get("metrics")
            and summary["metrics"].get("bright_net_repeatability_ok")
        ),
    }
    safety_ok = all(safety_checks.values())
    experiment_valid = bool(run_completed and safety_ok and all(experiment_checks.values()))
    summary["checks"] = {
        "safety": safety_checks,
        "experiment": experiment_checks,
    }
    summary["run_completed"] = bool(run_completed)
    summary["safety_ok"] = bool(safety_ok)
    summary["experiment_valid"] = bool(experiment_valid)
    summary["ok"] = bool(safety_ok and experiment_valid)
    summary["deadline"] = {
        "limit_s": args.max_total_s,
        "elapsed_s": round(deadline.elapsed_s(), 3),
        "exceeded": bool(deadline_exceeded),
    }
    summary["on_time"] = on_time_snapshot
    summary.update({
        "actual_laser_on_duration_known": duration_assessment[
            "actual_laser_on_duration_known"
        ],
        "actual_laser_on_duration_s": duration_assessment[
            "actual_laser_on_duration_s"
        ],
        "actual_laser_total_on_s": duration_assessment[
            "actual_laser_total_on_s"
        ],
        "laser_off_confirmation_gaps": duration_assessment[
            "laser_off_confirmation_gaps"
        ],
        "actual_laser_on_duration_note": duration_assessment[
            "actual_laser_on_duration_note"
        ],
    })
    if on_guard_error:
        summary["on_guard_error"] = on_guard_error
    if sequence_error:
        summary["error"] = sequence_error
    elif on_guard_error:
        summary["error"] = f"on-time limit failed: {on_guard_error}"
    elif cleanup_error:
        summary["error"] = f"final cleanup failed: {cleanup_error}"
    elif not safety_ok:
        summary["error"] = "safety confirmation missing; see checks/events"
    elif not experiment_valid:
        summary["error"] = "run completed but dark baseline/response/repeatability checks failed"

    return_code = 0 if summary["ok"] else 2
    if rows:
        try:
            write_frames_csv(out / "frames.csv", rows)
            summary["frames_csv"] = str(out / "frames.csv")
        except Exception as exc:  # noqa: BLE001
            summary["ok"] = False
            summary["error"] = f"frames csv serialization failed: {type(exc).__name__}: {exc}"
            return_code = 2
    try:
        summary["images_saved"] = 0
        write_json(out / "summary.json", summary)
        write_json_error = None
    except Exception as exc:  # noqa: BLE001
        write_json_error = f"summary serialization failed: {type(exc).__name__}: {exc}"
        print(f"ERROR writing summary: {type(exc).__name__}: {exc}", file=sys.stderr)
        return_code = 2
    if write_json_error:
        summary["ok"] = False
        summary["error"] = write_json_error
    print(summary.get("error") or "OK")
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
