"""Post-laser-off per-frame statistics entry (prepared, not field-run).

Hardware is touched only with BOTH ``--execute`` and ``--allow-laser-on``.
Sequence (normal order): confirm full off/zero -> laser ON at 0% -> fresh
post-on 0% power readback (new transaction/time) -> dwell -> normal ramp-up
through the configured levels (2 s default per step) -> capture pre-off
frames -> direct off event (zero request and off-call boundaries recorded
separately) -> post-off frames.  Any missing initial/step readback, missing
fresh post-on 0% readback, or missing off confirmation aborts further
opening and enters shutdown immediately.

Total duration budget (`--max-total-s`) is separate from the continuous
laser-on authorization (`--max-on-s`, required for --execute).  Ramp, capture
and wait operations preflight both limits plus a zero/off confirmation reserve;
if off confirmation is missing, actual on-duration is reported as unknown.
No image is saved: CSV rows are scalar statistics only, with camera ticks,
frame numbers, host monotonic receive times and command-call timestamps.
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
    BackgroundFrameCapture,
    Deadline,
    OnTimeGuard,
    assess_actual_on_duration,
    configure_camera,
    independent_off,
    laser_on_with_fresh_zero,
    monotonic_ns,
    parse_ramp_levels,
    phase_summary,
    power_readback_confirms,
    power_transaction_summary,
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
    "shutter": "Rolling",
    "exposure_ms": 1.0,
    "period_ms": 40.0,
    "width": 1024,
    "height": 1024,
    "offset_x": 2,
    "offset_y": 82,
    "baseline_s": 0.5,
    "pre_on_s": 1.0,
    "post_off_s": 5.0,
    "ramp_levels": "0,30,50,80,100",
    "ramp_dwell_s": 2.0,
    "max_total_s": 60.0,
    "max_on_s": None,
    "min_bright_contrast": 50.0,
}

# Cleanup budget is derived from the controller's retry/confirmation parameters
# plus explicit serial/scheduling/capture-read allowances.  It is used for the
# initial off, direct off, final cleanup and every preflight reserve.
CLEANUP_TIMING = cleanup_budget_breakdown()
CLEANUP_RESERVE_S = CLEANUP_TIMING["total_s"]

# Conservative planning budgets (seconds).  Actual checks use a wall deadline;
# these make the dry-run/startup reject plans whose serial, ramp and cleanup
# phases cannot fit the total limit.
BUDGET = {
    "camera_setup": 3.0,
    "laser_connect": 2.0,
    "initial_off": CLEANUP_RESERVE_S,
    "laser_on": 3.5,
    "power_step": 1.0,
    "fresh_zero_readback": 1.0,
    "direct_off": CLEANUP_RESERVE_S,
    "final_cleanup": CLEANUP_RESERVE_S,
    "capture_settle": 0.3,
}


def planned_seconds(args) -> float:
    ladder = parse_ramp_levels(args.ramp_levels)
    up = ramp_up_levels(args.power, ladder)
    return (
        BUDGET["camera_setup"]
        + BUDGET["laser_connect"]
        + BUDGET["initial_off"]
        + BUDGET["capture_settle"]
        + float(args.baseline_s)
        + BUDGET["laser_on"]
        + BUDGET["fresh_zero_readback"]
        + (1 + len(up)) * float(args.ramp_dwell_s)
        + len(up) * BUDGET["power_step"]
        + float(args.pre_on_s)
        + BUDGET["direct_off"]
        + float(args.post_off_s)
        + BUDGET["final_cleanup"]
    )


def planned_on_seconds(args) -> float:
    """Conservative continuous laser-on estimate for the approved sequence."""
    ladder = parse_ramp_levels(args.ramp_levels)
    up = ramp_up_levels(args.power, ladder)
    return (
        BUDGET["laser_on"]
        + BUDGET["fresh_zero_readback"]
        + (1 + len(up)) * float(args.ramp_dwell_s)
        + len(up) * BUDGET["power_step"]
        + float(args.pre_on_s)
        + BUDGET["direct_off"]
    )


def checkout_power_step(lc, percent: int, deadline: Deadline, label: str):
    """Set one ramp level and require its own readback confirmation."""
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


def wait_window(deadline: Deadline, seconds: float, capture, stage: str,
                on_guard: OnTimeGuard | None = None,
                cleanup_reserve_s: float = CLEANUP_RESERVE_S) -> None:
    """Wait in short slices; abort before starting if cleanup reserve cannot fit."""
    total = max(0.0, float(seconds))
    require_operation_window(
        deadline, on_guard, total, stage,
        cleanup_reserve_s=cleanup_reserve_s,
    )
    remaining = total
    while remaining > 0:
        if capture is not None and capture.errors:
            raise RuntimeError("camera capture error: " + "; ".join(capture.errors[:3]))
        chunk = min(0.1, remaining)
        require_operation_window(
            deadline, on_guard, chunk, stage,
            cleanup_reserve_s=cleanup_reserve_s,
        )
        deadline.sleep(chunk, stage)
        remaining -= chunk
    deadline.check(stage)
    if on_guard is not None:
        on_guard.check(stage)
    if capture is not None and capture.errors:
        raise RuntimeError("camera capture error: " + "; ".join(capture.errors[:3]))


def baseline_brightness(rows):
    if not rows:
        return None
    return {
        "frames": len(rows),
        "max_pixel_max": max(int(r["pixel_max"]) for r in rows),
        "mean_avg": round(sum(float(r["pixel_mean"]) for r in rows) / len(rows), 3),
        "count_ge_500": sum(int(r["count_ge_500"]) for r in rows),
        "count_ge_1000": sum(int(r["count_ge_1000"]) for r in rows),
    }


def post_off_analysis(rows, off_call_ns, brightness):
    if not rows or brightness is None:
        return None
    threshold_max = int(brightness["max_pixel_max"]) + 150
    post = [r for r in rows if int(r["host_monotonic_ns"]) >= off_call_ns]
    bright = [r for r in post if int(r["pixel_max"]) > threshold_max]
    last_bright = bright[-1] if bright else None
    return {
        "threshold_pixel_max": threshold_max,
        "post_off_frames": len(post),
        "post_off_bright_frames": len(bright),
        "last_bright_frame": None if last_bright is None else {
            "host_monotonic_ns": int(last_bright["host_monotonic_ns"]),
            "host_relative_to_off_call_boundary_s": round(
                (int(last_bright["host_monotonic_ns"]) - int(off_call_ns)) / 1e9, 6
            ),
            "frame_index": last_bright.get("frame_index"),
            "camera_timestamp_ticks": last_bright.get("camera_timestamp_ticks"),
            "camera_timestamp_s": last_bright.get("camera_timestamp_s"),
            "pixel_max": last_bright["pixel_max"],
            "pixel_mean": last_bright["pixel_mean"],
        },
        "timing_scope": (
            "reference is host monotonic call boundary immediately before the "
            "laser_off Python call, after the zero request; not serial transmit "
            "or physical light-off time"
        ),
        "note": (
            "Host receive times are recorded; camera ticks are SDK metadata and "
            "are not clock-aligned to the host.  Do not infer physical off "
            "latency without independent alignment."
        ),
    }


def main(argv=None, *, camera_factory=None, laser_factory=None, capture_factory=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--execute", action="store_true", help="actually open camera/laser")
    ap.add_argument("--allow-laser-on", action="store_true",
                    help="explicit operator authorization for real laser emission")
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--power", type=float, required=True,
                    help="target power percent (required, e.g. 80 or 100)")
    ap.add_argument("--ramp-levels", default=DEFAULTS["ramp_levels"])
    ap.add_argument("--ramp-dwell-s", type=float, default=DEFAULTS["ramp_dwell_s"])
    ap.add_argument("--serial", default=None)
    ap.add_argument("--shutter", default=DEFAULTS["shutter"], choices=["Rolling", "Global"])
    ap.add_argument("--exposure-ms", type=float, default=DEFAULTS["exposure_ms"])
    ap.add_argument("--period-ms", type=float, default=DEFAULTS["period_ms"])
    ap.add_argument("--width", type=int, default=DEFAULTS["width"])
    ap.add_argument("--height", type=int, default=DEFAULTS["height"])
    ap.add_argument("--offset-x", type=int, default=DEFAULTS["offset_x"])
    ap.add_argument("--offset-y", type=int, default=DEFAULTS["offset_y"])
    ap.add_argument("--baseline-s", type=float, default=DEFAULTS["baseline_s"])
    ap.add_argument("--pre-on-s", type=float, default=DEFAULTS["pre_on_s"])
    ap.add_argument("--post-off-s", type=float, default=DEFAULTS["post_off_s"])
    ap.add_argument("--max-total-s", type=float, default=DEFAULTS["max_total_s"])
    ap.add_argument("--max-on-s", type=float, default=DEFAULTS["max_on_s"],
                    help="separate continuous-on authorization; required for --execute")
    ap.add_argument("--min-bright-contrast", type=float,
                    default=DEFAULTS["min_bright_contrast"])
    ap.add_argument("--cooling", action="store_true")
    args = ap.parse_args(argv)

    try:
        require_finite("--power", args.power, minimum=0.0,
                       maximum=100.0, allow_minimum=False)
        for name, allow_zero in (
            ("--baseline-s", True), ("--pre-on-s", True), ("--post-off-s", True),
        ):
            require_finite(name, getattr(args, name[2:].replace("-", "_")),
                           minimum=0.0, allow_minimum=allow_zero)
        require_finite("--ramp-dwell-s", args.ramp_dwell_s, minimum=0.0,
                       allow_minimum=True)
        require_finite("--max-total-s", args.max_total_s, minimum=0.0,
                       allow_minimum=False)
        require_finite("--exposure-ms", args.exposure_ms, minimum=0.0,
                       allow_minimum=False)
        require_finite("--period-ms", args.period_ms, minimum=0.0,
                       allow_minimum=False)
        require_finite("--min-bright-contrast", args.min_bright_contrast,
                       minimum=0.0, allow_minimum=True)
        if args.max_on_s is not None:
            require_finite("--max-on-s", args.max_on_s, minimum=0.0,
                           allow_minimum=False)
    except ValueError as exc:
        ap.error(str(exc))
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
        print("Would: initial off/zero -> laser ON at 0% -> fresh 0% readback -> "
              "normal ramp up -> pre-off capture -> direct off -> post-off capture.")
        print("Ramp levels:", ramp_up_levels(args.power, ladder))
        print("Ramp dwell per level: %.1fs" % args.ramp_dwell_s)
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
            "port": args.port, "power": args.power,
            "shutter": args.shutter, "exposure_ms": args.exposure_ms,
            "period_ms": args.period_ms, "width": args.width, "height": args.height,
            "offset_x": args.offset_x, "offset_y": args.offset_y,
            "baseline_s": args.baseline_s, "pre_on_s": args.pre_on_s,
            "post_off_s": args.post_off_s, "out": args.out,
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
    if capture_factory is None:
        capture_factory = BackgroundFrameCapture

    deadline = Deadline(args.max_total_s)
    on_guard = OnTimeGuard(args.max_on_s)
    camera = None
    laser = None
    capture = None
    summary = {
        "ok": False,
        "run_completed": False,
        "safety_ok": False,
        "experiment_valid": False,
        "error": None,
        "events": {},
        "phases": {},
        "checks": {},
        "mode": "post_off_frame_stats",
        "normal_sequence": "initial_off -> laser_on_at_0pct -> fresh_zero_readback -> ramp_up",
        "off_event": "direct_power_zero_then_laser_off",
        "settings": {
            "port": args.port, "power": args.power, "ramp_levels": ladder,
            "ramp_dwell_s": args.ramp_dwell_s, "shutter": args.shutter,
            "exposure_ms": args.exposure_ms, "period_ms": args.period_ms,
            "width": args.width, "height": args.height,
            "offset_x": args.offset_x, "offset_y": args.offset_y,
            "baseline_s": args.baseline_s, "pre_on_s": args.pre_on_s,
            "post_off_s": args.post_off_s, "max_total_s": args.max_total_s,
            "max_on_s": args.max_on_s,
        },
        "planned_seconds": round(planned, 3),
        "planned_continuous_on_seconds": round(planned_on, 3),
        "max_on_s": args.max_on_s,
        "cleanup_reserve_s": CLEANUP_RESERVE_S,
        "cleanup_budget": CLEANUP_TIMING,
    }
    initial_off = None
    on_ok = False
    on_power_zero_ok = False
    on_record = None
    ramp_records = []
    off_event = None
    cleanup_result = None
    cleanup_error = None
    capture_stop_error = None
    rows = []
    capture_errors = []
    run_completed = False
    sequence_error = None
    on_guard_error = None
    # Keep partial command diagnostics visible even if an early failure aborts
    # the sequence before the normal summary assembly below.
    summary["events"]["ramp_up"] = ramp_records
    try:
        deadline.check("before laser connect")
        laser = laser_factory()
        laser.connect(args.port)
        deadline.check("after laser connect")
        # Full initial off / zero must both be confirmed before any ON command.
        initial_off = independent_off(laser, "initial_off")
        summary["events"]["initial_off"] = initial_off
        deadline.check("after initial off")
        if not initial_off["both_confirmed"]:
            raise RuntimeError(
                "initial off/zero not both confirmed; refusing to open laser: "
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
        capture = capture_factory(camera)
        capture.start()
        require_operation_window(
            deadline, None, 0.2, "capture thread settle",
            cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        deadline.sleep(0.2, "capture thread settle")
        capture.set_phase("baseline_off")
        wait_window(
            deadline, args.baseline_s, capture, "baseline window",
            cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        baseline_rows = [r for r in capture.snapshot() if r.get("phase") == "baseline_off"]
        if not baseline_rows:
            raise RuntimeError("no baseline frames captured")
        # Do not keep labeling later laser-on/ramp frames as baseline_off:
        # summary baseline is recomputed from phase labels after collection.
        capture.set_phase("ramp_up")

        # Normal order: laser ON at 0%, confirm, immediately obtain a NEW 0%
        # power readback, then ramp power gradually up.
        require_operation_window(
            deadline, None,
            BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
            "before laser_on", cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        on_guard.start("post_off_on_until_direct_off")
        on_guard.require(
            BUDGET["laser_on"] + BUDGET["fresh_zero_readback"],
            "before laser_on", reserve_s=CLEANUP_RESERVE_S,
        )
        on_record = laser_on_with_fresh_zero(laser, deadline, "laser_on_at_0pct")
        summary["events"]["laser_on"] = on_record
        on_ok = bool(on_record["confirmed"])
        on_power_zero_ok = bool(on_record["power_zero_readback_confirmed"])
        on_guard.check("after laser_on/fresh_zero")
        deadline.check("after laser on/fresh zero")
        if not on_ok:
            raise RuntimeError(
                f"laser_on not confirmed at 0%; refusing fresh zero/dwell/ramp: "
                f"{on_record.get('on_error')}"
            )
        if not on_power_zero_ok:
            raise RuntimeError(
                "fresh post-on 0% power readback not confirmed; refusing dwell/ramp: "
                f"{on_record['fresh_zero']}"
            )
        require_operation_window(
            deadline, on_guard, float(args.ramp_dwell_s), "dwell at 0%",
            cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        deadline.sleep(args.ramp_dwell_s, "dwell at 0%")
        on_guard.check("after 0% dwell")

        for level in ramp_up_levels(args.power, ladder):
            require_operation_window(
                deadline, on_guard,
                BUDGET["power_step"] + float(args.ramp_dwell_s),
                f"before ramp_up {level}pct",
                cleanup_reserve_s=CLEANUP_RESERVE_S,
            )
            on_guard.check(f"before ramp_up {level}pct")
            record = checkout_power_step(laser, level, deadline, f"ramp_up_{level}pct")
            ramp_records.append(record)
            if not record["confirmed"]:
                raise RuntimeError(
                    f"ramp_up_{level}pct readback not confirmed: "
                    f"power={record['power']} requested={record['power_requested']} "
                    f"valid={record['power_query_valid']} error={record['error']}"
                )
            require_operation_window(
                deadline, on_guard, float(args.ramp_dwell_s),
                f"dwell at {level}%", cleanup_reserve_s=CLEANUP_RESERVE_S,
            )
            on_guard.check(f"after ramp_up {level}pct")
            deadline.sleep(args.ramp_dwell_s, f"dwell at {level}%")
            on_guard.check(f"after dwell at {level}%")
        summary["events"]["ramp_up"] = ramp_records

        capture.set_phase("laser_on_pre_off")
        wait_window(
            deadline, args.pre_on_s, capture, "pre-off window", on_guard,
            cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        capture.set_phase("off_command_window")
        on_guard.check("before direct off event")
        off_event = independent_off(laser, "direct_off_event")
        summary["events"]["off_event"] = off_event
        if off_event["off_confirmed"]:
            on_guard.check("after direct off event")
            on_guard.stop()
        summary["events"]["zero_request"] = {
            "host_monotonic_ns": off_event["zero_requested_ns"],
            "host_wall_time_ns": off_event["zero_requested_wall_ns"],
            "timing_scope": "host call boundary before set_power(0); not serial/physical",
        }
        summary["events"]["off_request"] = {
            "host_monotonic_ns": off_event["off_requested_ns"],
            "host_wall_time_ns": off_event["off_requested_wall_ns"],
            "process": "called after the zero attempt",
            "timing_scope": "host call boundary before laser_off; not serial transmit/physical off",
        }
        deadline.check("after direct off event")
        if not off_event["off_confirmed"]:
            raise RuntimeError(
                "off event: laser_off not confirmed; stopping immediately: "
                f"{off_event.get('off_error')}"
            )
        if not off_event["zero_confirmed"]:
            raise RuntimeError(
                "off event: power zero not confirmed; stopping experiment: "
                f"{off_event.get('zero_error')}"
            )
        capture.set_phase("post_off_window")
        wait_window(
            deadline, args.post_off_s, capture, "post-off window",
            cleanup_reserve_s=CLEANUP_RESERVE_S,
        )
        rows = capture.snapshot()
        capture_errors = list(capture.errors)
        summary["phases"] = phase_summary(rows)
        baseline_rows = [r for r in rows if r.get("phase") == "baseline_off"]
        pre_rows = [r for r in rows if r.get("phase") == "laser_on_pre_off"]
        post_rows = [r for r in rows if r.get("phase") == "post_off_window"]
        summary["baseline"] = baseline_brightness(baseline_rows)
        summary["pre_off_brightness"] = baseline_brightness(pre_rows)
        summary["post_off_frame_count"] = len(post_rows)
        summary["post_off_analysis"] = post_off_analysis(
            rows, off_event["off_requested_ns"], summary.get("baseline")
        )
        if capture_errors:
            raise RuntimeError("frame capture errors: " + "; ".join(capture_errors[:3]))
        if not post_rows:
            raise RuntimeError("no post-off frames captured")
        run_completed = True
    except Exception as exc:  # noqa: BLE001
        sequence_error = f"{type(exc).__name__}: {exc}"
        summary["error"] = sequence_error
        run_completed = False
    finally:
        # Laser off MUST be attempted before any camera-thread/close/logging
        # cleanup; independent_off still calls laser_off if zeroing failed.
        if laser is not None:
            try:
                cleanup_result = independent_off(laser, "final_cleanup")
            except Exception as exc:  # noqa: BLE001
                cleanup_error = f"{type(exc).__name__}: {exc}"
            else:
                if not cleanup_result["both_confirmed"]:
                    cleanup_error = (
                        "final cleanup confirmation missing: "
                        f"zero={cleanup_result['zero_confirmed']} "
                        f"off={cleanup_result['off_confirmed']} "
                        f"zero_error={cleanup_result.get('zero_error')} "
                        f"off_error={cleanup_result.get('off_error')}"
                    )
            finally:
                try:
                    laser.close()
                except Exception as exc:  # noqa: BLE001
                    summary.setdefault("close_errors", []).append(
                        f"laser.close: {type(exc).__name__}: {exc}"
                    )
        summary["events"]["final_cleanup"] = cleanup_result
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
        if capture is not None:
            try:
                capture.stop()
            except Exception as exc:  # noqa: BLE001
                capture_stop_error = f"{type(exc).__name__}: {exc}"
            try:
                rows = capture.snapshot()
                capture_errors = list(capture.errors)
            except Exception as exc:  # noqa: BLE001
                summary.setdefault("capture_snapshot_errors", []).append(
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

    # Build final safety/data verdicts only after all cleanup attempts.
    deadline_exceeded = deadline.elapsed_s() > args.max_total_s
    on_time_snapshot = on_guard.snapshot()
    if not on_time_snapshot.get("within_limit") and not on_guard_error:
        on_guard_error = (
            f"max-on-s={args.max_on_s:g}s exceeded "
            f"(max_episode={on_time_snapshot.get('max_episode_s')}s)"
        )
    off_attempts = [
        rec for rec in [initial_off, off_event, cleanup_result]
        if rec is not None
    ]
    duration_assessment = assess_actual_on_duration(
        on_time_snapshot, [on_record] if on_record is not None else [],
        off_attempts, final_cleanup=cleanup_result,
        final_cleanup_required=bool(laser is not None),
    )
    on_time_snapshot.update(duration_assessment)
    safety_checks = {
        "initial_off_zero": bool(initial_off and initial_off.get("both_confirmed")),
        "laser_on_at_0pct": bool(on_ok and on_power_zero_ok),
        "ramp_steps": bool(ramp_records) and all(r.get("confirmed") for r in ramp_records),
        "off_event_zero": bool(off_event and off_event.get("both_confirmed")),
        "final_cleanup": bool(cleanup_result and cleanup_result.get("both_confirmed")),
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
    data_checks = {
        "run_completed": bool(run_completed),
        "no_sequence_error": not sequence_error,
        "no_capture_errors": not capture_errors,
        "no_capture_stop_error": not capture_stop_error,
        "baseline_frames": bool(summary.get("baseline")),
        "pre_off_frames": bool(summary.get("pre_off_brightness")),
        "post_off_frames": bool(summary.get("post_off_frame_count")),
        "bright_response": bool(
            summary.get("baseline")
            and summary.get("pre_off_brightness")
            and (
                float(summary["pre_off_brightness"]["mean_avg"])
                - float(summary["baseline"]["mean_avg"])
                >= float(args.min_bright_contrast)
            )
        ),
        "post_off_analysis": bool(summary.get("post_off_analysis")),
        "no_cleanup_error": not cleanup_error,
        "no_original_error": not sequence_error,
        "no_close_errors": not summary.get("close_errors"),
        "no_capture_snapshot_errors": not summary.get("capture_snapshot_errors"),
    }
    safety_ok = all(safety_checks.values())
    experiment_valid = bool(run_completed and safety_ok and all(data_checks.values()))
    summary["checks"] = {
        "safety": safety_checks,
        "data_and_experiment": data_checks,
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
    elif capture_stop_error:
        summary["error"] = f"camera thread stop failed: {capture_stop_error}"
    elif not safety_ok:
        summary["error"] = "safety confirmation missing; see checks/events"
    elif not experiment_valid:
        summary["error"] = "run finished but experiment validity checks failed"
    if capture_stop_error:
        summary["capture_stop_error"] = capture_stop_error
    if capture_errors:
        summary["capture_errors"] = capture_errors

    return_code = 0 if summary["ok"] else 2
    if summary["ok"]:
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
