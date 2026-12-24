"""Prepared (not executed) Global-shutter formal scan parameter check.

Camera-only entry: no laser, no XPS, no motion, no external shutter.  It opens
the Andor camera only when ``--execute`` is supplied, reads per-frame metadata,
and writes scalar CSV rows plus a JSON validation summary (no images/HDF5).

Nominal formal defaults mirror the existing fly-scan controls: Global shutter,
0.4 ms exposure, 11.73 ms frame period.  ROI position is explicit:
``--roi-role centered_baseline`` requires offset (0,0) (centered reference
only), while ``--roi-role formal_optical_path`` requires offset (2,82) for the
known formal optical path.  Confirm exposure/ROI/period and operator
authorization before an actual field run.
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
    configure_camera,
    frame_row,
    phase_summary,
    require_finite,
    require_new_output_dir,
    write_frames_csv,
    write_json,
)


def timing_validation(rows, requested_period_s: float) -> dict:
    tolerance = max(50e-6, abs(requested_period_s) * 0.01)
    intervals = []
    failures = []
    by_index = {}
    for row in rows:
        idx = row.get("frame_index")
        if idx is not None:
            by_index[int(idx)] = row
    prev = None
    prev_tick = None
    for row in rows:
        tick = row.get("camera_timestamp_ticks")
        if tick is None:
            failures.append({"frame_index": row.get("frame_index"), "reason": "missing_ticks"})
            prev = row
            prev_tick = None
            continue
        tick = int(tick)
        if prev_tick is not None and prev is not None:
            hz = row.get("camera_timestamp_frequency")
            dt = None
            if hz:
                dt = (tick - prev_tick) / float(hz)
            if dt is None or dt <= 0:
                failures.append({
                    "frame_index": row.get("frame_index"),
                    "reason": "non_positive_or_missing_interval",
                    "interval_s": dt,
                })
            else:
                intervals.append(dt)
                if abs(dt - requested_period_s) > tolerance:
                    failures.append({
                        "frame_index": row.get("frame_index"),
                        "reason": "interval_deviation_exceeds_tolerance",
                        "interval_s": dt,
                        "expected_s": requested_period_s,
                        "tolerance_s": tolerance,
                    })
        prev = row
        prev_tick = tick
    interval_avg = (sum(intervals) / len(intervals)) if intervals else None
    return {
        "expected_period_s": requested_period_s,
        "tolerance_s": tolerance,
        "frames_with_intervals": len(intervals),
        "interval_avg_s": interval_avg,
        "interval_min_s": (min(intervals) if intervals else None),
        "interval_max_s": (max(intervals) if intervals else None),
        "achieved_fps": ((1.0 / interval_avg) if interval_avg else None),
        "interval_failure_count": len(failures),
        "interval_failures": failures[:20],
        "frame_index_count": len(by_index),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--execute", action="store_true", help="actually open the camera")
    ap.add_argument("--frames", type=int, default=500)
    ap.add_argument("--exposure-ms", type=float, default=0.4)
    ap.add_argument("--period-ms", type=float, default=11.73)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=1024)
    ap.add_argument("--offset-x", type=int, default=0)
    ap.add_argument("--offset-y", type=int, default=0)
    ap.add_argument("--roi-role", choices=["centered_baseline", "formal_optical_path"],
                    default="centered_baseline",
                    help="explicit role; formal optical path requires offset (2,82)")
    ap.add_argument("--serial", default=None)
    ap.add_argument("--cooling", action="store_true")
    args = ap.parse_args(argv)

    try:
        require_finite("--exposure-ms", args.exposure_ms, minimum=0.0,
                       allow_minimum=False)
        require_finite("--period-ms", args.period_ms, minimum=0.0,
                       allow_minimum=False)
    except ValueError as exc:
        ap.error(str(exc))
    if args.frames < 2:
        ap.error("--frames must be >= 2")
    expected_offsets = {
        "centered_baseline": (0, 0),
        "formal_optical_path": (2, 82),
    }[args.roi_role]
    if (args.offset_x, args.offset_y) != expected_offsets:
        ap.error(
            f"--roi-role {args.roi_role} requires offset "
            f"({expected_offsets[0]},{expected_offsets[1]}), got "
            f"({args.offset_x},{args.offset_y}); default (0,0) is only the centered baseline"
        )
    if not args.execute:
        print("DRY-RUN: no hardware opened and no files written.")
        print("Would validate Global shutter camera-only with:", {
            "frames": args.frames, "exposure_ms": args.exposure_ms,
            "period_ms": args.period_ms, "width": args.width,
            "height": args.height, "offset_x": args.offset_x,
            "offset_y": args.offset_y, "roi_role": args.roi_role,
            "out": args.out,
        })
        print("ROI role:", args.roi_role,
              "(centered_baseline offset 0,0; formal_optical_path offset 2,82)")
        return 0

    out = require_new_output_dir(args.out)
    from hardware.Andor.andor_camera import AndorCamera

    camera = None
    summary = {
        "ok": False,
        "error": None,
        "scope": "camera only; no laser/XPS/motion/external shutter",
        "requested": {
            "shutter": "Global",
            "frames": args.frames,
            "exposure_ms": args.exposure_ms,
            "period_ms": args.period_ms,
            "width": args.width,
            "height": args.height,
            "offset_x": args.offset_x,
            "offset_y": args.offset_y,
            "roi_role": args.roi_role,
        },
        "roi_role": args.roi_role,
    }
    rows = []
    try:
        camera = AndorCamera(
            serial_number=args.serial,
            exposure_s=max(1e-6, args.exposure_ms / 1000.0),
            continuous_fps=0.0,
            cooling=bool(args.cooling),
        )
        config = configure_camera(
            camera, shutter="Global", exposure_ms=args.exposure_ms,
            period_ms=args.period_ms, width=args.width, height=args.height,
            offset_x=args.offset_x, offset_y=args.offset_y, metadata=True,
        )
        summary["camera_config"] = config
        summary["shutter_readback"] = config.get("shutter_readback")
        summary["period_readback_s"] = config.get("period_readback_s")
        if str(config.get("shutter_readback", "")).lower() != "global":
            raise RuntimeError("Global shutter readback failed")
        camera.start_acquisition()
        time.sleep(0.15)
        for _ in range(args.frames):
            image = camera.read_newest_image()
            rows.append(frame_row(camera, image, phase="formal_global"))
        summary["phases"] = phase_summary(rows)
        summary["timing"] = timing_validation(rows, args.period_ms / 1000.0)
        drops = sum(1 for r in rows if r.get("dropped_frame_flag"))
        invalid = sum(1 for r in rows if r.get("frame_valid") is False)
        bad_shapes = sum(
            1 for r in rows
            if int(r.get("width", -1)) != args.width
            or int(r.get("height", -1)) != args.height
        )
        summary["frame_checks"] = {
            "frames": len(rows),
            "dropped_frame_flags": drops,
            "invalid_timestamp_frames": invalid,
            "shape_mismatch_frames": bad_shapes,
        }
        summary["validation_failures"] = []
        if drops:
            summary["validation_failures"].append("dropped_frame_flags")
        if invalid:
            summary["validation_failures"].append("invalid_timestamp_frames")
        if bad_shapes:
            summary["validation_failures"].append("shape_mismatch_frames")
        if summary["timing"]["interval_failure_count"]:
            summary["validation_failures"].append("timestamp_interval_failures")
        summary["validation_passed"] = not summary["validation_failures"]
        summary["ok"] = bool(summary["validation_passed"])
        summary["images_saved"] = 0
        summary["frames_csv"] = str(out / "frames.csv")
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return_code = 2
    else:
        return_code = 0 if summary.get("ok") else 2
    finally:
        if camera is not None:
            try:
                camera.stop_acquisition()
            except Exception:
                pass
            camera.close()
        if rows:
            try:
                write_frames_csv(out / "frames.csv", rows)
            except Exception as exc:  # noqa: BLE001
                summary.setdefault("errors", []).append(f"frames csv: {exc}")
        try:
            write_json(out / "summary.json", summary)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR writing summary: {exc}", file=sys.stderr)
    print(summary.get("error") or "OK")
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
