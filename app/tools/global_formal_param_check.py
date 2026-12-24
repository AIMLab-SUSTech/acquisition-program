"""Global-shutter formal camera ROI/timing validation (camera only).

This entry opens the Andor camera only when ``--execute`` is supplied.  Its
hot capture loop is deliberately lightweight: it copies per-frame timestamp
metadata and shape/type, but does not compute whole-image statistics or write
to disk until acquisition has stopped.  That separates timestamp continuity
from the more expensive image statistics still used by the dark-field and
laser field scripts.

Nominal formal defaults mirror the existing fly-scan controls: Global shutter,
0.4 ms exposure, 11.73 ms frame period.  ROI position is explicit:
``--roi-role centered_baseline`` requires offset (0,0) (centered reference
only), while ``--roi-role formal_optical_path`` requires offset (2,82) for the
known formal optical path.  Confirm exposure/ROI/period and operator
authorization before an actual field run.
"""
from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

APP_DIR = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from laser_camera_field_common import (  # noqa: E402
    configure_camera,
    phase_summary,
    require_finite,
    require_new_output_dir,
    write_frames_csv,
    write_json,
)

# New Global-validation schema.  Image-stat columns are retained in the header
# for consumers of the earlier schema but remain empty: this path must not do
# full-frame statistics inside the acquisition loop.
GLOBAL_FRAME_CSV_FIELDS = [
    "phase",
    "capture_index",
    "frame_index",
    "camera_timestamp_ticks",
    "camera_timestamp_frequency",
    "camera_timestamp_s",
    "exposure_time_actual_s",
    "frame_interval_s",
    "frame_valid",
    "dropped_frame_flag",
    "segment",
    "width",
    "height",
    "image_ndim",
    "dtype",
    "driver_perf_counter_ns",
    "host_read_start_perf_counter_ns",
    "host_perf_counter_ns",
    "host_process_done_perf_counter_ns",
    "read_duration_ns",
    "process_duration_ns",
    "pixel_min",
    "pixel_max",
    "pixel_mean",
    "pixel_p99",
    "count_ge_500",
    "count_ge_1000",
    "count_ge_55000",
]
_PIXEL_STAT_FIELDS = (
    "pixel_min",
    "pixel_max",
    "pixel_mean",
    "pixel_p99",
    "count_ge_500",
    "count_ge_1000",
    "count_ge_55000",
)


def _parse_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_flag(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, np.integer)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def make_global_frame_row(
    camera: Any,
    image: Any,
    *,
    capture_index: int,
    read_start_perf_counter_ns: int,
    read_done_perf_counter_ns: int,
    phase: str = "formal_global",
) -> dict[str, Any]:
    """Copy timing/shape metadata immediately; do not compute image stats here."""
    timing = getattr(camera, "last_timing", None)
    if not isinstance(timing, dict):
        raise RuntimeError("per-frame metadata is missing (MetadataTimestamp required)")
    # Copy immediately, before local attribute or image processing can extend.
    timing_copy = dict(timing)
    image_arr = np.asarray(image)
    if image_arr.ndim != 2:
        raise RuntimeError(f"unexpected image ndim: {image_arr.shape}")
    process_done_ns = time.perf_counter_ns()
    driver_perf = _parse_int(timing_copy.get("host_perf_counter_ns"))
    row: dict[str, Any] = {
        "phase": str(phase),
        "capture_index": int(capture_index),
        "frame_index": _parse_int(timing_copy.get("frame_index")),
        "camera_timestamp_ticks": _parse_int(timing_copy.get("camera_timestamp_ticks")),
        "camera_timestamp_frequency": _parse_float(
            timing_copy.get("camera_timestamp_frequency")
        ),
        "camera_timestamp_s": _parse_float(timing_copy.get("camera_timestamp_s")),
        "exposure_time_actual_s": _parse_float(
            timing_copy.get("exposure_time_actual_s")
        ),
        "frame_interval_s": _parse_float(timing_copy.get("frame_interval_s")),
        "frame_valid": _parse_flag(timing_copy.get("frame_valid")),
        "dropped_frame_flag": _parse_flag(timing_copy.get("dropped_frame_flag")),
        "segment": _parse_int(timing_copy.get("segment")),
        "width": int(image_arr.shape[1]),
        "height": int(image_arr.shape[0]),
        "image_ndim": int(image_arr.ndim),
        "dtype": str(image_arr.dtype),
        "driver_perf_counter_ns": driver_perf,
        "host_read_start_perf_counter_ns": int(read_start_perf_counter_ns),
        "host_perf_counter_ns": int(read_done_perf_counter_ns),
        "host_process_done_perf_counter_ns": int(process_done_ns),
        "read_duration_ns": int(read_done_perf_counter_ns - read_start_perf_counter_ns),
        "process_duration_ns": int(process_done_ns - read_done_perf_counter_ns),
    }
    for key in _PIXEL_STAT_FIELDS:
        row[key] = None
    return row


def timing_validation(rows: list[dict[str, Any]], requested_period_s: float) -> dict[str, Any]:
    """Validate frame sequence + camera timestamp intervals without image stats."""
    period = float(requested_period_s)
    tolerance = max(50e-6, abs(period) * 0.01)
    intervals: list[float] = []
    valid_intervals: list[float] = []
    failures: list[dict[str, Any]] = []
    frame_index_failures: list[dict[str, Any]] = []
    segment_changes: list[dict[str, Any]] = []
    invalid_frame_indices: list[int] = []
    dropped_frame_indices: list[int] = []
    boundary_rows: set[int] = set()
    by_index: dict[int, dict[str, Any]] = {}
    prev_index: int | None = None
    prev_segment: int | None = None
    prev_tick: int | None = None

    for row_pos, row in enumerate(rows):
        raw_index = row.get("frame_index")
        idx = _parse_int(raw_index)
        if idx is None:
            frame_index_failures.append({
                "row": row_pos,
                "frame_index": raw_index,
                "reason": "missing_or_invalid_frame_index",
            })
            boundary_rows.add(row_pos)
            prev_index = None
        else:
            sequence_failure: str | None = None
            if idx in by_index:
                sequence_failure = "duplicate_frame_index"
            elif row_pos == 0 and idx != 0:
                sequence_failure = "first_frame_index_not_zero"
            elif prev_index is not None and idx != prev_index + 1:
                sequence_failure = (
                    "duplicate_or_non_increasing_frame_index"
                    if idx <= prev_index
                    else "frame_index_gap"
                )
            if sequence_failure:
                frame_index_failures.append({
                    "row": row_pos,
                    "frame_index": idx,
                    "previous_frame_index": prev_index,
                    "reason": sequence_failure,
                })
                boundary_rows.add(row_pos)
            by_index[idx] = row
            prev_index = idx

        valid_flag = _parse_flag(row.get("frame_valid"))
        if valid_flag is False:
            invalid_frame_indices.append(idx if idx is not None else row_pos)
            boundary_rows.add(row_pos)
        drop_flag = _parse_flag(row.get("dropped_frame_flag"))
        if drop_flag is True:
            dropped_frame_indices.append(idx if idx is not None else row_pos)
            boundary_rows.add(row_pos)

        segment = _parse_int(row.get("segment"))
        if segment is not None:
            if prev_segment is not None and segment != prev_segment:
                segment_changes.append({
                    "row": row_pos,
                    "frame_index": idx,
                    "previous_segment": prev_segment,
                    "segment": segment,
                })
                boundary_rows.add(row_pos)
            prev_segment = segment
        else:
            prev_segment = None

        raw_tick = row.get("camera_timestamp_ticks")
        tick = _parse_int(raw_tick)
        if tick is None:
            failures.append({
                "row": row_pos,
                "frame_index": idx,
                "reason": "missing_ticks",
            })
            boundary_rows.add(row_pos)
            prev_tick = None
            continue
        if prev_tick is not None:
            hz = _parse_float(row.get("camera_timestamp_frequency"))
            dt = ((tick - prev_tick) / hz) if hz is not None and hz > 0 else None
            if dt is None or dt <= 0:
                failures.append({
                    "row": row_pos,
                    "frame_index": idx,
                    "reason": "non_positive_or_missing_interval",
                    "interval_s": dt,
                })
                boundary_rows.add(row_pos)
            else:
                intervals.append(dt)
                if abs(dt - period) > tolerance:
                    failures.append({
                        "row": row_pos,
                        "frame_index": idx,
                        "reason": "interval_deviation_exceeds_tolerance",
                        "interval_s": dt,
                        "expected_s": period,
                        "tolerance_s": tolerance,
                    })
                    boundary_rows.add(row_pos)
                else:
                    valid_intervals.append(dt)
        prev_tick = tick

    interval_avg = (sum(intervals) / len(intervals)) if intervals else None
    valid_avg = (sum(valid_intervals) / len(valid_intervals)) if valid_intervals else None
    return {
        "expected_period_s": period,
        "tolerance_s": tolerance,
        "frames_with_intervals": len(intervals),
        "valid_interval_count": len(valid_intervals),
        "interval_avg_s": interval_avg,
        "interval_min_s": (min(intervals) if intervals else None),
        "interval_max_s": (max(intervals) if intervals else None),
        "achieved_fps": ((1.0 / interval_avg) if interval_avg else None),
        "valid_interval_avg_s": valid_avg,
        "valid_achieved_fps": ((1.0 / valid_avg) if valid_avg else None),
        "interval_failure_count": len(failures),
        "interval_failures": failures[:20],
        "frame_index_count": len(by_index),
        "frame_index_failure_count": len(frame_index_failures),
        "frame_index_failures": frame_index_failures[:20],
        "segment_change_count": len(segment_changes),
        "segment_changes": segment_changes[:20],
        "invalid_timestamp_frames": len(invalid_frame_indices),
        "invalid_frame_indices": invalid_frame_indices,
        "dropped_frame_flags": len(dropped_frame_indices),
        "dropped_frame_indices": dropped_frame_indices,
        "boundary_row_indices": sorted(boundary_rows),
    }


def validate_capture(
    rows: list[dict[str, Any]],
    *,
    requested_frames: int,
    requested_width: int,
    requested_height: int,
    requested_period_s: float,
    stream_events: list[dict[str, Any]] | None = None,
    expected_dtype: str = "uint16",
) -> dict[str, Any]:
    timing = timing_validation(rows, requested_period_s)
    events = list(stream_events or [])
    shape_bad: list[int] = []
    dtype_bad: list[int] = []
    for row_pos, row in enumerate(rows):
        idx = _parse_int(row.get("frame_index"))
        label = idx if idx is not None else row_pos
        ndim = _parse_int(row.get("image_ndim"))
        width = _parse_int(row.get("width"))
        height = _parse_int(row.get("height"))
        if (
            (ndim is not None and ndim != 2)
            or width is None
            or height is None
            or width != int(requested_width)
            or height != int(requested_height)
        ):
            shape_bad.append(label)
        if "dtype" in row and str(row.get("dtype")) != str(expected_dtype):
            dtype_bad.append(label)

    failures: list[str] = []
    if len(rows) != int(requested_frames):
        failures.append("frame_count_mismatch")
    if timing["frame_index_failure_count"]:
        failures.append("frame_index_sequence")
    if timing["invalid_timestamp_frames"]:
        failures.append("invalid_timestamp_frames")
    if timing["dropped_frame_flags"]:
        failures.append("dropped_frame_flags")
    if shape_bad:
        failures.append("shape_mismatch_frames")
    if dtype_bad:
        failures.append("dtype_mismatch_frames")
    if timing["interval_failure_count"]:
        failures.append("timestamp_interval_failures")
    if timing["segment_change_count"]:
        failures.append("segment_changes")
    if events:
        failures.append("stream_events")

    checks = {
        "expected_frames": int(requested_frames),
        "frames": len(rows),
        "complete": len(rows) == int(requested_frames),
        "dropped_frame_flags": timing["dropped_frame_flags"],
        "invalid_timestamp_frames": timing["invalid_timestamp_frames"],
        "shape_mismatch_frames": len(shape_bad),
        "dtype_mismatch_frames": len(dtype_bad),
    }
    return {
        "timing": timing,
        "frame_checks": checks,
        "stream_event_count": len(events),
        "validation_failures": failures,
        "validation_passed": not failures,
    }


def _stats_ms_from_ns(values_ns: list[int]) -> dict[str, Any]:
    values = sorted(float(v) for v in values_ns if v is not None)
    if not values:
        return {
            "n": 0,
            "min_ms": None,
            "median_ms": None,
            "p95_ms": None,
            "max_ms": None,
            "mean_ms": None,
        }

    def percentile(p: float) -> float:
        if len(values) == 1:
            return values[0]
        pos = (len(values) - 1) * p
        lo = int(pos)
        hi = min(lo + 1, len(values) - 1)
        frac = pos - lo
        return values[lo] * (1.0 - frac) + values[hi] * frac

    return {
        "n": len(values),
        "min_ms": round(values[0] / 1e6, 6),
        "median_ms": round(percentile(0.5) / 1e6, 6),
        "p95_ms": round(percentile(0.95) / 1e6, 6),
        "max_ms": round(values[-1] / 1e6, 6),
        "mean_ms": round(sum(values) / len(values) / 1e6, 6),
    }


def _segment_ranges(count: int, boundary_rows: list[int]) -> list[tuple[int, int]]:
    boundaries = sorted({int(b) for b in boundary_rows if 0 < int(b) < count})
    edges = [0] + boundaries + [count]
    return [(a, b - 1) for a, b in zip(edges, edges[1:]) if b > a]


def host_diagnostics(
    rows: list[dict[str, Any]],
    timing: dict[str, Any],
) -> dict[str, Any]:
    """Host processing/lag diagnostics using interval differences only.

    Host spans use ``host_perf_counter_ns`` (or legacy ``host_monotonic_ns``
    when replaying older CSVs) within one clock.  Camera spans use
    ``camera_timestamp_ticks / frequency``.  Absolute timestamps from the two
    clocks are never subtracted.
    """
    host_key = None
    if any("host_perf_counter_ns" in row for row in rows):
        host_key = "host_perf_counter_ns"
    elif any("host_monotonic_ns" in row for row in rows):
        host_key = "host_monotonic_ns"
    host_times = [_parse_int(row.get(host_key)) if host_key else None for row in rows]
    read_values = [v for v in (_parse_int(r.get("read_duration_ns")) for r in rows) if v is not None]
    process_values = [
        v for v in (_parse_int(r.get("process_duration_ns")) for r in rows) if v is not None
    ]
    driver_to_host = []
    for row in rows:
        driver = _parse_int(row.get("driver_perf_counter_ns"))
        host = _parse_int(row.get("host_perf_counter_ns"))
        if driver is not None and host is not None:
            driver_to_host.append(host - driver)

    boundaries = list(timing.get("boundary_row_indices", []))
    segments: list[dict[str, Any]] = []
    for start, end in _segment_ranges(len(rows), boundaries):
        host_span_s = None
        if (
            host_key is not None
            and all(host_times[i] is not None for i in range(start, end + 1))
        ):
            host_span_s = (host_times[end] - host_times[start]) / 1e9
        camera_span_s: float | None = 0.0
        camera_intervals: list[float] = []
        for i in range(start + 1, end + 1):
            tick_prev = _parse_int(rows[i - 1].get("camera_timestamp_ticks"))
            tick = _parse_int(rows[i].get("camera_timestamp_ticks"))
            hz = _parse_float(rows[i].get("camera_timestamp_frequency"))
            if tick_prev is None or tick is None or hz is None or hz <= 0:
                camera_span_s = None
                break
            dt = (tick - tick_prev) / hz
            if dt <= 0:
                camera_span_s = None
                break
            camera_intervals.append(dt)
            camera_span_s += dt
        relative_lag_s = None
        if host_span_s is not None and camera_span_s is not None:
            relative_lag_s = host_span_s - camera_span_s
        median_camera_s = None
        if camera_intervals:
            ordered = sorted(camera_intervals)
            median_camera_s = ordered[(len(ordered) - 1) // 2]
        equivalent_lag_frames = None
        if relative_lag_s is not None and median_camera_s and median_camera_s > 0:
            equivalent_lag_frames = relative_lag_s / median_camera_s
        quarter_lags = None
        lag_growth_ms = None
        if (
            host_key is not None
            and all(host_times[i] is not None for i in range(start, end + 1))
        ):
            points = sorted({start + (end - start) * q // 4 for q in (1, 2, 3, 4)})
            point_set = set(points)
            cumulative: dict[int, float] = {start: 0.0}
            cumulative_lag = 0.0
            valid_quarter = True
            for i in range(start + 1, end + 1):
                tick_prev = _parse_int(rows[i - 1].get("camera_timestamp_ticks"))
                tick = _parse_int(rows[i].get("camera_timestamp_ticks"))
                hz = _parse_float(rows[i].get("camera_timestamp_frequency"))
                if (
                    tick_prev is None
                    or tick is None
                    or hz is None
                    or hz <= 0
                    or tick <= tick_prev
                ):
                    valid_quarter = False
                    break
                host_delta = (host_times[i] - host_times[i - 1]) / 1e9
                camera_delta = (tick - tick_prev) / hz
                cumulative_lag += host_delta - camera_delta
                if i in point_set:
                    cumulative[i] = cumulative_lag
            if valid_quarter and all(p in cumulative for p in point_set):
                quarter_lags = [
                    round(cumulative[p] * 1000.0, 6) for p in points
                ]
                if len(quarter_lags) >= 2:
                    lag_growth_ms = round(
                        quarter_lags[-1] - quarter_lags[0], 6
                    )
        segments.append({
            "start_row": start,
            "end_row": end,
            "frames": end - start + 1,
            "start_frame_index": _parse_int(rows[start].get("frame_index")),
            "end_frame_index": _parse_int(rows[end].get("frame_index")),
            "camera_span_ms": (
                round(camera_span_s * 1000.0, 6) if camera_span_s is not None else None
            ),
            "host_span_ms": (
                round(host_span_s * 1000.0, 6) if host_span_s is not None else None
            ),
            "relative_lag_ms": (
                round(relative_lag_s * 1000.0, 6) if relative_lag_s is not None else None
            ),
            "equivalent_lag_frames": (
                round(equivalent_lag_frames, 6)
                if equivalent_lag_frames is not None
                else None
            ),
            "quarter_relative_lag_ms": quarter_lags,
            "quarter_lag_growth_ms": lag_growth_ms,
            "camera_avg_frame_ms": (
                round((camera_span_s / (end - start)) * 1000.0, 6)
                if camera_span_s is not None and end > start
                else None
            ),
            "host_avg_frame_ms": (
                round((host_span_s / (end - start)) * 1000.0, 6)
                if host_span_s is not None and end > start
                else None
            ),
        })

    host_intervals = []
    for i in range(1, len(rows)):
        if host_times[i] is not None and host_times[i - 1] is not None:
            host_intervals.append(host_times[i] - host_times[i - 1])
    return {
        "host_timestamp_field": host_key,
        "clock_scope": (
            "host spans use perf_counter_ns differences (legacy fallback: "
            "monotonic_ns) and camera spans use tick/frequency differences; "
            "absolute clocks from different domains are never subtracted"
        ),
        "read_duration_ms": _stats_ms_from_ns(read_values),
        "process_duration_ms": _stats_ms_from_ns(process_values),
        "driver_to_host_read_ms": _stats_ms_from_ns(driver_to_host),
        "host_frame_interval_ms": _stats_ms_from_ns(host_intervals),
        "boundary_row_indices": boundaries,
        "segment_count": len(segments),
        "segments": segments,
    }


def _snapshot_stream_events(camera: Any) -> list[dict[str, Any]]:
    events = getattr(camera, "stream_events", None)
    if not isinstance(events, (list, tuple)):
        return []
    snapshot: list[dict[str, Any]] = []
    for event in events:
        if isinstance(event, dict):
            snapshot.append(dict(event))
        else:
            snapshot.append({"event": str(event)})
    return snapshot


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
        print("Capture loop: lightweight metadata-only; verification fail-fast on stream timeout.")
        return 0

    out = require_new_output_dir(args.out)
    from hardware.Andor.andor_camera import AndorCamera

    camera = None
    rows: list[dict[str, Any]] = []
    stream_events: list[dict[str, Any]] = []
    runtime_errors: list[str] = []
    capture_error: str | None = None
    capture_elapsed_s: float | None = None
    summary: dict[str, Any] = {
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
            "capture_mode": "lightweight_metadata_only",
        },
        "roi_role": args.roi_role,
        "images_saved": 0,
        "frames_csv": str(out / "frames.csv"),
    }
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
        set_verification = getattr(camera, "set_verification_mode", None)
        if callable(set_verification):
            set_verification(True)
            summary["verification_mode"] = "fail_fast_on_stream_timeout"
        else:
            summary["verification_mode"] = "unavailable"
        camera.start_acquisition()
        capture_started_ns = time.perf_counter_ns()
        for frame_pos in range(args.frames):
            read_start_ns = time.perf_counter_ns()
            image = camera.read_newest_image()
            read_done_ns = time.perf_counter_ns()
            row = make_global_frame_row(
                camera,
                image,
                capture_index=frame_pos,
                read_start_perf_counter_ns=read_start_ns,
                read_done_perf_counter_ns=read_done_ns,
            )
            rows.append(row)
        capture_elapsed_s = (time.perf_counter_ns() - capture_started_ns) / 1e9
        camera.stop_acquisition()
    except Exception as exc:  # noqa: BLE001
        capture_error = f"{type(exc).__name__}: {exc}"
        summary["error"] = capture_error
    finally:
        if camera is not None:
            try:
                stream_events = _snapshot_stream_events(camera)
            except Exception as exc:  # noqa: BLE001
                runtime_errors.append(f"stream events snapshot: {type(exc).__name__}: {exc}")
            try:
                camera.stop_acquisition()
            except Exception as exc:  # noqa: BLE001
                runtime_errors.append(f"stop_acquisition: {type(exc).__name__}: {exc}")
            try:
                camera.close()
            except Exception as exc:  # noqa: BLE001
                runtime_errors.append(f"close: {type(exc).__name__}: {exc}")

    summary["stream_events"] = stream_events
    if capture_elapsed_s is not None:
        summary["capture_elapsed_s"] = capture_elapsed_s
    validation = validate_capture(
        rows,
        requested_frames=args.frames,
        requested_width=args.width,
        requested_height=args.height,
        requested_period_s=args.period_ms / 1000.0,
        stream_events=stream_events,
    )
    validation_failures = list(validation["validation_failures"])
    if capture_error:
        validation_failures.insert(0, "capture_exception")
    summary["phases"] = phase_summary(rows)
    summary["timing"] = validation["timing"]
    summary["frame_checks"] = validation["frame_checks"]
    summary["stream_event_count"] = len(stream_events)
    summary["validation_failures"] = validation_failures
    summary["validation_passed"] = not validation_failures
    summary["host_diagnostics"] = host_diagnostics(rows, validation["timing"])
    summary["errors"] = list(runtime_errors)
    summary["ok"] = bool(summary["validation_passed"] and not capture_error and not runtime_errors)

    output_errors: list[str] = []
    if rows:
        try:
            write_frames_csv(
                out / "frames.csv", rows, fieldnames=GLOBAL_FRAME_CSV_FIELDS
            )
        except Exception as exc:  # noqa: BLE001
            output_errors.append(f"frames csv: {type(exc).__name__}: {exc}")
    if output_errors:
        summary["output_errors"] = list(output_errors)
        summary["errors"].extend(output_errors)
        summary["ok"] = False

    summary_write_error = None
    try:
        write_json(out / "summary.json", summary)
    except Exception as exc:  # noqa: BLE001
        summary_write_error = f"summary json: {type(exc).__name__}: {exc}"

    if summary.get("ok") and summary_write_error is None:
        print("OK")
        return 0
    problem_parts: list[str] = []
    if summary.get("error"):
        problem_parts.append(str(summary["error"]))
    if summary["validation_failures"]:
        problem_parts.append("validation_failed=" + ",".join(summary["validation_failures"]))
    if stream_events:
        event_text = ", ".join(
            f"{e.get('event', 'event')}@{e.get('frame_index', '?')}"
            for e in stream_events
        )
        problem_parts.append("stream_events=[" + event_text + "]")
    problem_parts.extend(str(item) for item in summary.get("errors", []))
    if summary_write_error:
        problem_parts.append(summary_write_error)
    if not problem_parts:
        problem_parts.append("capture did not pass validation")
    print("FAILED: " + "; ".join(problem_parts))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
