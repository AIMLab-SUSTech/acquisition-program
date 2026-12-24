"""Prepared (not executed) dark-field-zero and recovery repeatability entry.

Hardware is touched only with BOTH ``--execute`` and ``--allow-laser-on``.
Every cycle records separate zero-confirmed and off-confirmed results, then
captures scalar-only frame statistics for dark (laser off, power 0) and
working-power recovery.  No images are saved.  Camera pixels are only a
repeatability signal; camera darkness is never used as proof of laser off.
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
    capture_for,
    configure_camera,
    phase_summary,
    power_transaction_summary,
    require_new_output_dir,
    transaction_summary,
    write_frames_csv,
    write_json,
)


def set_zero(lc):
    lc.set_power(0)
    zero_ok = bool(
        getattr(lc, "power_query_valid", False)
        and getattr(lc, "power", None) == 0
        and getattr(lc, "power_requested", None) == 0
    )
    return {
        "zero_confirmed": zero_ok,
        "zero_transaction": power_transaction_summary(
            getattr(lc, "last_power_transaction", None)
        ),
    }


def command_off(lc):
    off_ok = bool(lc.laser_off(verify=True))
    return {
        "off_confirmed": off_ok,
        "off_transaction": transaction_summary(
            getattr(lc, "last_transaction", None)
        ),
    }


def spread(values):
    if not values:
        return None
    lo, hi = min(values), max(values)
    avg = sum(values) / len(values)
    return {
        "count": len(values),
        "min": round(lo, 3),
        "max": round(hi, 3),
        "avg": round(avg, 3),
        "range": round(hi - lo, 3),
        "relative_range": (round((hi - lo) / avg, 6) if avg else None),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="new/empty output directory")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--allow-laser-on", action="store_true",
                    help="explicit operator authorization for real laser emission")
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--power", type=float, required=True)
    ap.add_argument("--cycles", type=int, default=3)
    ap.add_argument("--dark-s", type=float, default=0.5)
    ap.add_argument("--on-s", type=float, default=1.0)
    ap.add_argument("--settle-s", type=float, default=0.5)
    ap.add_argument("--max-total-s", type=float, default=30.0)
    ap.add_argument("--serial", default=None)
    ap.add_argument("--shutter", default="Rolling", choices=["Rolling", "Global"])
    ap.add_argument("--exposure-ms", type=float, default=1.0)
    ap.add_argument("--period-ms", type=float, default=40.0)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=1024)
    ap.add_argument("--offset-x", type=int, default=2)
    ap.add_argument("--offset-y", type=int, default=82)
    ap.add_argument("--cooling", action="store_true")
    args = ap.parse_args(argv)

    if args.cycles < 1:
        ap.error("--cycles must be >= 1")
    if not (0 < args.power <= 100):
        ap.error("--power must be within (0, 100]")
    if min(args.dark_s, args.on_s, args.settle_s) < 0:
        ap.error("durations must be non-negative")
    estimate = args.cycles * (args.dark_s + args.on_s + 2 * args.settle_s) + 2.0
    if estimate > args.max_total_s:
        ap.error(f"estimated sequence {estimate:.1f}s exceeds --max-total-s")

    if not args.execute:
        print("DRY-RUN: no hardware opened and no files written.")
        print("Would run", args.cycles, "dark/bright cycles at", args.power, "%")
        print("Settings:", {
            "port": args.port, "out": args.out, "shutter": args.shutter,
            "exposure_ms": args.exposure_ms, "period_ms": args.period_ms,
            "width": args.width, "height": args.height,
            "offset_x": args.offset_x, "offset_y": args.offset_y,
            "dark_s": args.dark_s, "on_s": args.on_s,
            "settle_s": args.settle_s, "max_total_s": args.max_total_s,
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
    summary = {"ok": False, "error": None, "cycles": [], "phases": {}}
    rows = []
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
        time.sleep(max(0.0, args.settle_s))

        laser = LaserController()
        laser.connect(args.port)
        start = time.monotonic()

        def check_deadline():
            if time.monotonic() - start > args.max_total_s:
                raise RuntimeError("max-total-s exceeded")

        for cycle in range(1, args.cycles + 1):
            check_deadline()
            zero = set_zero(laser)
            command_off_result = command_off(laser)
            summary["cycles"].append({
                "cycle": cycle,
                "pre_dark_zero": zero,
                "pre_dark_off": command_off_result,
            })
            if not command_off_result["off_confirmed"]:
                raise RuntimeError(f"cycle {cycle}: off not confirmed before dark")
            time.sleep(max(0.0, args.settle_s))
            dark_phase = f"cycle_{cycle}_dark_off"
            dark_count = capture_for(camera, args.dark_s, dark_phase, rows)
            if dark_count == 0:
                raise RuntimeError(f"cycle {cycle}: no dark frames captured")

            power_tx = laser.set_power(args.power)
            summary["cycles"][-1]["bright_power_request"] = power_tx
            summary["cycles"][-1]["bright_power_transaction"] = power_transaction_summary(
                getattr(laser, "last_power_transaction", None)
            )
            on_ok = bool(laser.laser_on(verify=True))
            summary["cycles"][-1]["on_confirmed"] = on_ok
            summary["cycles"][-1]["on_transaction"] = transaction_summary(
                getattr(laser, "last_transaction", None)
            )
            if not on_ok:
                raise RuntimeError(f"cycle {cycle}: laser_on not confirmed")
            time.sleep(max(0.0, args.settle_s))
            bright_phase = f"cycle_{cycle}_bright_{int(round(args.power))}pct"
            bright_count = capture_for(camera, args.on_s, bright_phase, rows)
            if bright_count == 0:
                raise RuntimeError(f"cycle {cycle}: no bright frames captured")

        # Final off must be separately confirmed.
        final_zero = set_zero(laser)
        final_off = command_off(laser)
        summary["final_off"] = {"zero": final_zero, "off": final_off}
        if not final_off["off_confirmed"]:
            raise RuntimeError("final off not confirmed")
        check_deadline()

        summary["phases"] = phase_summary(rows)
        dark_means = [
            summary["phases"][f"cycle_{i}_dark_off"]["mean_avg"]
            for i in range(1, args.cycles + 1)
            if f"cycle_{i}_dark_off" in summary["phases"]
        ]
        bright_means = [
            summary["phases"][f"cycle_{i}_bright_{int(round(args.power))}pct"]["mean_avg"]
            for i in range(1, args.cycles + 1)
            if f"cycle_{i}_bright_{int(round(args.power))}pct" in summary["phases"]
        ]
        summary["repeatability"] = {
            "dark_cycle_means": dark_means,
            "bright_cycle_means": bright_means,
            "dark_mean_spread": spread(dark_means),
            "bright_mean_spread": spread(bright_means),
            "note": (
                "Camera pixels are a repeatability signal only; dark frames do "
                "not prove laser off.  Confirm off/zero separately from device "
                "readback and independent hardware safety."
            ),
        }
        write_frames_csv(out / "frames.csv", rows)
        summary["frames_csv"] = str(out / "frames.csv")
        summary["images_saved"] = 0
        summary["ok"] = True
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"{type(exc).__name__}: {exc}"
        try:
            if laser is not None:
                summary["emergency_off"] = {
                    "zero": set_zero(laser),
                    "off": command_off(laser),
                }
        except Exception as off_exc:  # noqa: BLE001
            summary["emergency_off_error"] = f"{type(off_exc).__name__}: {off_exc}"
        return_code = 2
    else:
        return_code = 0
    finally:
        if laser is not None:
            try:
                summary["final_cleanup"] = {
                    "zero": set_zero(laser),
                    "off": command_off(laser),
                }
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
