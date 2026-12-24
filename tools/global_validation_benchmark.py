"""Offline synthetic benchmark: old Global frame_row path vs lightweight path.

No camera, no serial, no laser, no disk output.  Both loops share the same
fake read and 1024x1024 uint16 image so the comparison isolates per-frame host
processing in the Global validation path.

Usage:
    python tools/global_validation_benchmark.py --frames 500 --long-frames 10000
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

APP = Path(__file__).resolve().parents[1] / "app"
TOOLS = APP / "tools"
sys.path[:0] = [str(APP), str(TOOLS)]

import global_formal_param_check as global_check  # noqa: E402
from laser_camera_field_common import frame_row  # noqa: E402


class FakeReadCamera:
    def __init__(self, image):
        self.image = image
        self.i = 0
        self.last_timing = None

    def read_newest_image(self):
        i = self.i
        self.i += 1
        tick = 1_000_000_000 + i * 469_000
        self.last_timing = {
            "frame_index": i,
            "camera_timestamp_ticks": tick,
            "camera_timestamp_frequency": 40_000_000.0,
            "camera_timestamp_s": tick / 40_000_000.0,
            "host_perf_counter_ns": time.perf_counter_ns(),
            "exposure_time_actual_s": 0.0003973,
            "frame_interval_s": 0.011725,
            "frame_valid": True,
            "dropped_frame_flag": False,
            "segment": 0,
        }
        return self.image


def _stats_ms(values_ns):
    values = sorted(values_ns)
    if not values:
        return {"n": 0, "p50_ms": None, "p95_ms": None, "max_ms": None, "mean_ms": None}
    def pct(p):
        pos = (len(values) - 1) * p
        lo = int(pos)
        hi = min(lo + 1, len(values) - 1)
        return values[lo] * (1 - (pos - lo)) + values[hi] * (pos - lo)
    return {
        "n": len(values),
        "p50_ms": pct(0.5) / 1e6,
        "p95_ms": pct(0.95) / 1e6,
        "max_ms": values[-1] / 1e6,
        "mean_ms": sum(values) / len(values) / 1e6,
    }


def run_loop(mode: str, frames: int, image: np.ndarray) -> dict:
    camera = FakeReadCamera(image)
    per_frame: list[int] = []
    rows = []
    total_start = time.perf_counter()
    for i in range(frames):
        read_start = time.perf_counter_ns()
        frame_start = read_start
        camera.read_newest_image()
        read_done = time.perf_counter_ns()
        row = None
        if mode == "old_frame_row":
            row = frame_row(camera, image, phase="formal_global")
        else:
            row = global_check.make_global_frame_row(
                camera,
                image,
                capture_index=i,
                read_start_perf_counter_ns=read_start,
                read_done_perf_counter_ns=read_done,
            )
        per_frame.append(time.perf_counter_ns() - frame_start)
        rows.append(row)
    elapsed = time.perf_counter() - total_start
    stats = _stats_ms(per_frame)
    return {
        "mode": mode,
        "frames": frames,
        "elapsed_s": elapsed,
        "throughput_fps": (frames / elapsed) if elapsed > 0 else None,
        **stats,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--frames", type=int, default=500)
    ap.add_argument("--long-frames", type=int, default=10000)
    args = ap.parse_args(argv)
    if args.frames < 1 or args.long_frames < 1:
        ap.error("frame counts must be positive")
    rng = np.random.default_rng(12345)
    image = np.clip(rng.normal(122.0, 8.0, size=(1024, 1024)), 0, 65535).astype(
        np.uint16
    )
    # Warm-up both paths so interpreter/numpy caches are not counted.
    for mode in ("old_frame_row", "lightweight"):
        run_loop(mode, 10, image)
    old = run_loop("old_frame_row", args.frames, image)
    new = run_loop("lightweight", args.frames, image)
    long_new = run_loop("lightweight", args.long_frames, image)
    result = {
        "kind": "synthetic-offline; fake read; no SDK/camera/disk in loop",
        "image_shape": [1024, 1024],
        "image_dtype": "uint16",
        "period_ms": 11.73,
        "frames": args.frames,
        "old_frame_row": old,
        "lightweight": new,
        "speedup_elapsed": old["elapsed_s"] / new["elapsed_s"] if new["elapsed_s"] else None,
        "lightweight_long": long_new,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
