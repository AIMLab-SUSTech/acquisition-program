"""Dark-field zero and recovery repeatability entry (prepared, not field-run).

Two explicitly different experiments are supported via ``--mode``:

* ``power_zero`` (default): laser stays enabled after initial full off; each
  cycle ramps power up normally (2 s per step), captures bright, ramps down
  normally to 0%, and captures dark while power is zero and the laser is still
  enabled.  This is the dark-field power-zero/recovery experiment.
* ``full_off_restart``: each cycle starts from a confirmed full laser-off,
  turns the laser on at 0%, ramps up, captures bright, ramps down, commands
  full off (zero request and laser_off), requires both confirmations, then
  captures dark with the laser fully off.  This is the full-off/restart
  experiment.

Hardware is touched only with BOTH ``--execute`` and ``--allow-laser-on``.
No images are saved.  Camera darkness is a signal for repeatability only and
is never accepted as proof of laser off.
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
    capture_for,
    configure_camera,
    independent_off,
    monotonic_ns,
    parse_ramp_levels,
    phase_summary,
    power_readback_confirms,
    power_transaction_summary,
    ramp_down_levels,
    ramp_up_levels,
    require_new_output_dir,
    transaction_summary,
    write_frames_csv,
    write_json,
)

DEFAULTS = {
    "mode": "power_zero",
    "power": None,
    "cycles": 3,
    "ramp_levels": "0,30,50,80,100",
    "ramp_dwell_s": 2.0,
    "dark_s": 0.5,
    "bright_s": 1.0,
    "settle_s": 0.5,
    "max_total_s": 180.0,
    "min_bright_contrast": 50.0,
    "max_bright_rel_range": 0.20,
    "max_dark_rel_range": 0.20,
    "shutter": "Rolling",
    "exposure_ms": 1.0,
    "period_ms": 40.0,
    "width": 1024,
    "height": 1024,
    "offset_x": 2,
    "offset_y": 82,
}

BUDGET = {
    "camera_setup": 3.0,
    "laser_connect": 2.0,
    "initial_off": 7.0,
    "laser_on": 3.5,
    "power_step": 1.0,
    "full_off": 7.0,
    "final_cleanup": 7.0,
}


def planned_seconds(args) -> float:
    ladder = parse_ramp_levels(args.ramp_levels)
    up = ramp_up_levels(args.power, ladder)
    down = ramp_down_levels(args.power, ladder)
    base = (
        BUDGET["camera_setup"]
        + BUDGET["laser_connect"]
        + BUDGET["initial_off"]
        + BUDGET["final_cleanup"]
    )
    step_up = len(up) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    step_down = len(down) * (BUDGET["power_step"] + float(args.ramp_dwell_s))
    if args.mode == "power_zero":
        base += BUDGET["laser_on"] + float(args.ramp_dwell_s) + float(args.settle_s) + float(args.dark_s)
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
            + float(args.ramp_dwell_s)
            + step_up
            + float(args.settle_s)
            + float(args.bright_s)
            + step_down
            + BUDGET["full_off"]
            + float(args.settle_s)
            + float(args.dark_s)
        )
    return base + float(args.cycles) * per_cycle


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
    deadline.check(f"before {label}")
    requested_ns = monotonic_ns()
    error = None
    ok = False
    try:
        ok = bool(lc.laser_on(verify=True))
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    returned_ns = monotonic_ns()
    power_zero_ok = power_readback_confirms(lc, 0)
    try:
        tx = transaction_summary(getattr(lc, "last_transaction", None))
    except Exception as exc:  # noqa: BLE001
        tx = {"serialization_error": f"{type(exc).__name__}: {exc}"}
    deadline.check(f"after {label}")
    return {
        "label": label,
        "requested_ns": requested_ns,
        "returned_ns": returned_ns,
        "confirmed": bool(ok),
        "power_zero_readback_confirmed": bool(power_zero_ok),
        "error": error,
        "transaction": tx,
    }


def ramp_to(lc, target, ladder, dwell_s, deadline, records, direction: str, cycle: int):
    levels = ramp_up_levels(target, ladder) if direction == "up" else ramp_down_levels(target, ladder)
    for level in levels:
        label = f"cycle_{cycle}_{direction}_{level}pct"
        record = checkout_power_step(lc, level, deadline, label)
        records.append(record)
        if not record["confirmed"]:
            raise RuntimeError(
                f"{label} readback not confirmed: power={record['power']} "
                f"requested={record['power_requested']} "
                f"valid={record['power_query_valid']} error={record['error']}"
            )
        deadline.sleep(dwell_s, f"dwell {label}")


def capture_phase(camera, deadline, phase, seconds, settle_s, rows):
    deadline.sleep(settle_s, f"settle before {phase}")
    deadline.check(f"before capture {phase}")
    count = capture_for(camera, seconds, phase, rows, deadline)
    deadline.check(f"after capture {phase}")
    return count


def evaluate_cycles(cycle_meta, phases, args):
    cycle_metrics = []
    for meta in cycle_meta:
        b = phases.get(meta["bright_phase"])
        d = phases.get(meta["dark_phase"])
        if b and d:
            contrast = float(b["mean_avg"]) - float(d["mean_avg"])
            cycle_metrics.append({
                "cycle": meta["cycle"],
                "bright_phase": meta["bright_phase"],
                "dark_phase": meta["dark_phase"],
                "bright_frames": b.get("frames"),
                "dark_frames": d.get("frames"),
                "bright_mean": b.get("mean_avg"),
                "dark_mean": d.get("mean_avg"),
                "bright_pixel_max": b.get("pixel_max"),
                "dark_pixel_max": d.get("pixel_max"),
                "bright_minus_dark_mean": round(contrast, 3),
                "bright_response_ok": bool(contrast >= float(args.min_bright_contrast)),
            })
        else:
            cycle_metrics.append({
                "cycle": meta["cycle"],
                "bright_phase": meta["bright_phase"],
                "dark_phase": meta["dark_phase"],
                "bright_frames": None if b is None else b.get("frames"),
                "dark_frames": None if d is None else d.get("frames"),
                "bright_response_ok": False,
                "missing_phase": True,
            })
    bright_means = [
        float(m["bright_mean"]) for m in cycle_metrics if m.get("bright_mean") is not None
    ]
    dark_means = [
        float(m["dark_mean"]) for m in cycle_metrics if m.get("dark_mean") is not None
    ]
    bright_spread = spread(bright_means)
    dark_spread = spread(dark_means)
    bright_repeat_ok = bool(
        bright_spread
        and bright_spread["count"] == len(cycle_meta)
        and bright_spread["relative_range"] is not None
        and bright_spread["relative_range"] <= float(args.max_bright_rel_range)
    )
    dark_repeat_ok = bool(
        dark_spread
        and dark_spread["count"] == len(cycle_meta)
        and dark_spread["relative_range"] is not None
        and dark_spread["relative_range"] <= float(args.max_dark_rel_range)
    )
    return {
        "cycles": cycle_metrics,
        "all_bright_responses_ok": bool(
            cycle_metrics and all(m.get("bright_response_ok") for m in cycle_metrics)
        ),
        "bright_mean_spread": bright_spread,
        "dark_mean_spread": dark_spread,
        "bright_repeatability_ok": bright_repeat_ok,
        "dark_repeatability_ok": dark_repeat_ok,
        "criteria": {
            "min_bright_contrast": float(args.min_bright_contrast),
            "max_bright_rel_range": float(args.max_bright_rel_range),
            "max_dark_rel_range": float(args.max_dark_rel_range),
        },
    }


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
    ap.add_argument("--ramp-levels", default=DEFAULTS["ramp_levels"])
    ap.add_argument("--ramp-dwell-s", type=float, default=DEFAULTS["ramp_dwell_s"])
    ap.add_argument("--dark-s", type=float, default=DEFAULTS["dark_s"])
    ap.add_argument("--bright-s", "--on-s", dest="bright_s", type=float,
                    default=DEFAULTS["bright_s"])
    ap.add_argument("--settle-s", type=float, default=DEFAULTS["settle_s"])
    ap.add_argument("--max-total-s", type=float, default=DEFAULTS["max_total_s"])
    ap.add_argument("--min-bright-contrast", type=float,
                    default=DEFAULTS["min_bright_contrast"])
    ap.add_argument("--max-bright-rel-range", type=float,
                    default=DEFAULTS["max_bright_rel_range"])
    ap.add_argument("--max-dark-rel-range", type=float,
                    default=DEFAULTS["max_dark_rel_range"])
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

    if args.cycles < 1:
        ap.error("--cycles must be >= 1")
    if not (0 < args.power <= 100):
        ap.error("--power must be within (0, 100]")
    if min(args.dark_s, args.bright_s, args.settle_s, args.ramp_dwell_s) < 0:
        ap.error("durations must be non-negative")
    if args.ramp_dwell_s < 2.0:
        ap.error("--ramp-dwell-s must be >= 2.0 for the approved field sequence")
    if args.max_total_s <= 0:
        ap.error("--max-total-s must be positive")
    if args.min_bright_contrast < 0:
        ap.error("--min-bright-contrast must be >= 0")
    for name in ("max_bright_rel_range", "max_dark_rel_range"):
        if getattr(args, name) < 0:
            ap.error(f"--{name.replace('_','-')} must be >= 0")
    ladder = parse_ramp_levels(args.ramp_levels)
    planned = planned_seconds(args)
    if planned > args.max_total_s:
        ap.error(
            f"planned sequence {planned:.1f}s (serial+ramp+cleanup) exceeds "
            f"--max-total-s {args.max_total_s:.1f}s"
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
        print("Ramp up:", ramp_up_levels(args.power, ladder),
              "down:", ramp_down_levels(args.power, ladder),
              "dwell=%.1fs" % args.ramp_dwell_s)
        print("Planned conservative seconds incl. serial/ramp/cleanup: %.1f / %.1f"
              % (planned, args.max_total_s))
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

    out = require_new_output_dir(args.out)
    if camera_factory is None:
        from hardware.Andor.andor_camera import AndorCamera as camera_factory
    if laser_factory is None:
        from laser_controller import LaserController as laser_factory

    deadline = Deadline(args.max_total_s)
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
            "ramp_dwell_s": args.ramp_dwell_s, "dark_s": args.dark_s,
            "bright_s": args.bright_s, "settle_s": args.settle_s,
            "shutter": args.shutter, "exposure_ms": args.exposure_ms,
            "period_ms": args.period_ms, "width": args.width,
            "height": args.height, "offset_x": args.offset_x,
            "offset_y": args.offset_y, "max_total_s": args.max_total_s,
            "min_bright_contrast": args.min_bright_contrast,
            "max_bright_rel_range": args.max_bright_rel_range,
            "max_dark_rel_range": args.max_dark_rel_range,
        },
        "planned_seconds": round(planned, 3),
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
        # The approved order is laser-on at 0% first, then normal ramp.
        if args.mode == "power_zero":
            on_record = command_on(laser, deadline, "laser_on_at_0pct_initial")
            on_records.append(on_record)
            deadline.sleep(args.ramp_dwell_s, "dwell at 0% initial")
            if not on_record["confirmed"]:
                raise RuntimeError("laser_on at 0% not confirmed; refusing dark/recovery cycle")
            if not on_record.get("power_zero_readback_confirmed"):
                raise RuntimeError(
                    "power readback at 0% not confirmed after laser_on; refusing cycles"
                )
            # Initial dark is power 0% while laser remains enabled.
            capture_phase(camera, deadline, "initial_dark_0pct", args.dark_s,
                          args.settle_s, rows)
            for cycle in range(1, args.cycles + 1):
                deadline.check(f"cycle {cycle} entry")
                bright_phase = f"cycle_{cycle}_bright_{int(round(args.power))}pct"
                dark_phase = f"cycle_{cycle}_dark_0pct"
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "up", cycle)
                bright_count = capture_phase(camera, deadline, bright_phase,
                                             args.bright_s, args.settle_s, rows)
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "down", cycle)
                dark_count = capture_phase(camera, deadline, dark_phase,
                                           args.dark_s, args.settle_s, rows)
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
                on_record = command_on(laser, deadline, f"cycle_{cycle}_laser_on_at_0pct")
                on_records.append(on_record)
                deadline.sleep(args.ramp_dwell_s, f"cycle {cycle} dwell at 0%")
                if not on_record["confirmed"]:
                    raise RuntimeError(f"cycle {cycle}: laser_on not confirmed; refusing ramp")
                if not on_record.get("power_zero_readback_confirmed"):
                    raise RuntimeError(
                        f"cycle {cycle}: power readback at 0% not confirmed after laser_on"
                    )
                bright_phase = f"cycle_{cycle}_bright_{int(round(args.power))}pct"
                dark_phase = f"cycle_{cycle}_dark_full_off"
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "up", cycle)
                bright_count = capture_phase(camera, deadline, bright_phase,
                                             args.bright_s, args.settle_s, rows)
                ramp_to(laser, args.power, ladder, args.ramp_dwell_s, deadline,
                        ramp_records, "down", cycle)
                deadline.sleep(args.settle_s, f"cycle {cycle} settle before full off")
                cycle_off = independent_off(laser, f"cycle_{cycle}_full_off")
                full_off_records.append(cycle_off)
                summary["events"].setdefault("full_off_cycles", []).append(cycle_off)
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
        "within_deadline": not deadline_exceeded,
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
        "bright_responses": bool(
            summary.get("metrics") and summary["metrics"].get("all_bright_responses_ok")
        ),
        "bright_repeatability": bool(
            summary.get("metrics") and summary["metrics"].get("bright_repeatability_ok")
        ),
        "dark_repeatability": bool(
            summary.get("metrics") and summary["metrics"].get("dark_repeatability_ok")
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
    if sequence_error:
        summary["error"] = sequence_error
    elif cleanup_error:
        summary["error"] = f"final cleanup failed: {cleanup_error}"
    elif not safety_ok:
        summary["error"] = "safety confirmation missing; see checks/events"
    elif not experiment_valid:
        summary["error"] = "run completed but bright response/repeatability checks failed"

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
