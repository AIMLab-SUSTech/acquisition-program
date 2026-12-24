"""Prepared (not executed) post-laser-off per-frame statistics entry.

Hardware is touched only with BOTH ``--execute`` and ``--allow-laser-on``.
No image is saved: CSV rows contain only scalar statistics, camera ticks,
frame numbers, host monotonic times and command/query timestamps.

Purpose: compare camera-frame timestamps/host receive times around an
explicit command-off event, so queued/buffered frames can be distinguished
from an actual continuing optical response.  Camera timestamps are SDK
metadata and are not yet aligned to the host clock; this script does not
claim a physical off-latency in seconds.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from laser_camera_field_common import (  # noqa: E402
    BackgroundFrameCapture,
    configure_camera,
    power_transaction_summary,
    require_new_output_dir,
    transaction_summary,
    write_frames_csv,
    write_json,
)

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
}

def off_transaction_summary(tx):
    return transaction_summary(tx)

def ensure_off(lc, label):
    lc.set_power(0)
    zero_ok = bool(
        getattr(lc, "power_query_valid", False)
        and getattr(lc, "power", None) == 0
        and getattr(lc, "power_requested", None) == 0
    )
    power_tx = power_transaction_summary(
        getattr(lc, "last_power_transaction", None)
    )
    off_ok = lc.laser_off(verify=True)
    return {
        "label": label,
        "off_confirmed": bool(off_ok),
        "zero_confirmed": bool(zero_ok),
        "off_transaction": off_transaction_summary(
            getattr(lc, "last_transaction", None)
        ),
        "power_transaction": power_tx,
    }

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

def post_off_analysis(rows, off_request_ns, brightness):
    if not rows or brightness is None:
        return None
    threshold_max = int(brightness["max_pixel_max"]) + 150
    post = [r for r in rows if int(r["host_monotonic_ns"]) >= off_request_ns]
    bright = [r for r in post if int(r["pixel_max"]) > threshold_max]
    last_bright = bright[-1] if bright else None
    return {
        "threshold_pixel_max": threshold_max,
        "post_off_frames": len(post),
        "post_off_bright_frames": len(bright),
        "last_bright_frame": None if last_bright is None else {
            "host_monotonic_ns": int(last_bright["host_monotonic_ns"]),
            "host_relative_to_off_s": round(
                (int(last_bright["host_monotonic_ns"]) - int(off_request_ns)) / 1e9, 6
            ),
            "frame_index": last_bright.get("frame_index"),
            "camera_timestamp_ticks": last_bright.get("camera_timestamp_ticks"),
            "camera_timestamp_s": last_bright.get("camera_timestamp_s"),
            "pixel_max": last_bright["pixel_max"],
            "pixel_mean": last_bright["pixel_mean"],
        },
        "note": (
            "host receive times are recorded; camera ticks are SDK metadata and "
            "are not clock-aligned to the host.  Do not infer physical off latency "
            "from this summary without an independent time alignment."
        ),
    }

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--execute", action="store_true", help="actually open camera/laser")
    ap.add_argument("--allow-laser-on", action="store_true",
                    help="explicit operator authorization for real laser emission")
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--power", type=float, required=True,
                    help="working power percent (required, e.g. 80 or 100)")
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
    ap.add_argument("--cooling", action="store_true")
    args = ap.parse_args(argv)

    if not (0 <= args.power <= 100):
        ap.error("--power must be within 0..100")
    if args.baseline_s < 0 or args.pre_on_s < 0 or args.post_off_s < 0:
        ap.error("window seconds must be non-negative")
    if args.pre_on_s + args.post_off_s > 20.0:
        ap.error("pre-on + post-off window must stay within 20 s for this prepared entry")

    if not args.execute:
        print("DRY-RUN: no hardware opened and no files written.")
        print("Would use camera Rolling/Global metadata capture and laser ON then OFF.")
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

    out = require_new_output_dir(args.out)
    from hardware.Andor.andor_camera import AndorCamera
    from laser_controller import LaserController

    camera = None
    laser = None
    capture = None
    summary = {"ok": False, "error": None, "events": {}, "phases": {}}
    try:
        camera = AndorCamera(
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
        capture = BackgroundFrameCapture(camera)
        capture.start()
        time.sleep(0.2)
        capture.set_phase("baseline_off")
        time.sleep(max(0.0, args.baseline_s))
        baseline_rows = [
            r for r in capture.snapshot() if r.get("phase") == "baseline_off"
        ]
        summary["baseline"] = baseline_brightness(baseline_rows)
        if not baseline_rows:
            raise RuntimeError("no baseline frames captured")

        laser = LaserController()
        laser.connect(args.port)
        init_off = ensure_off(laser, "initial_off")
        summary["events"]["initial_off"] = init_off
        if not init_off["off_confirmed"]:
            raise RuntimeError("initial off not confirmed")
        summary["power_set_before_on"] = laser.set_power(args.power)
        summary["power_transaction_before_on"] = power_transaction_summary(
            getattr(laser, "last_power_transaction", None)
        )
        on_ok = laser.laser_on(verify=True)
        summary["events"]["laser_on"] = {
            "confirmed": bool(on_ok),
            "transaction": off_transaction_summary(getattr(laser, "last_transaction", None)),
        }
        if not on_ok:
            raise RuntimeError("laser_on not confirmed; refusing to continue")

        capture.set_phase("laser_on_pre_off")
        time.sleep(max(0.0, args.pre_on_s))
        capture.set_phase("off_command_window")
        off_request_mono_ns = time.monotonic_ns()
        off_request_wall_ns = time.time_ns()
        summary["events"]["off_request"] = {
            "host_monotonic_ns": off_request_mono_ns,
            "host_wall_time_ns": off_request_wall_ns,
        }
        zero_result = ensure_off(laser, "post_test_off")
        summary["events"]["off_command"] = {
            **zero_result,
            "host_monotonic_ns_return": time.monotonic_ns(),
            "host_wall_time_ns_return": time.time_ns(),
        }
        capture.set_phase("post_off_window")
        time.sleep(max(0.0, args.post_off_s))
        if capture.errors:
            raise RuntimeError("frame capture errors: " + "; ".join(capture.errors[:3]))
        rows = capture.snapshot()
        summary["phases"] = {}
        # Group by phase for readability; use a lightweight local grouping.
        by_phase = {}
        for row in rows:
            by_phase.setdefault(row.get("phase"), []).append(row)
        for phase, entries in by_phase.items():
            summary["phases"][phase] = {
                "frames": len(entries),
                "mean_avg": round(sum(float(r["pixel_mean"]) for r in entries) / len(entries), 3),
                "pixel_max": max(int(r["pixel_max"]) for r in entries),
            }
        summary["post_off_analysis"] = post_off_analysis(
            rows, off_request_mono_ns, summary.get("baseline")
        )
        if not zero_result["off_confirmed"]:
            raise RuntimeError("final off not confirmed after post-off window")
        write_frames_csv(out / "frames.csv", rows)
        summary["ok"] = True
        summary["frames_csv"] = str(out / "frames.csv")
        summary["images_saved"] = 0
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"{type(exc).__name__}: {exc}"
        try:
            if laser is not None:
                summary["emergency_off"] = ensure_off(laser, "emergency_off")
        except Exception as off_exc:  # noqa: BLE001
            summary["emergency_off_error"] = f"{type(off_exc).__name__}: {off_exc}"
        return_code = 2
    else:
        return_code = 0
    finally:
        if capture is not None:
            capture.stop()
        if laser is not None:
            try:
                zero = ensure_off(laser, "final_cleanup")
                summary["events"]["final_cleanup"] = zero
            except Exception as exc:  # noqa: BLE001
                summary["final_cleanup_error"] = f"{type(exc).__name__}: {exc}"
            laser.close()
        if camera is not None:
            try:
                camera.stop_acquisition()
            except Exception:
                pass
            camera.close()
        try:
            write_json(out / "summary.json", summary)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR writing summary: {exc}", file=sys.stderr)
    print(summary.get("error") or "OK")
    return return_code

if __name__ == "__main__":
    raise SystemExit(main())
