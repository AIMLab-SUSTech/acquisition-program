"""现场入口：仅相机时间戳模式，不连接 XPS / 不做运动。

This entry is safe to review offline; running it opens only the Andor camera.
It does NOT configure external latch, GPIO, XPS, motion, laser or shutter.
Field use requires camera hardware only and operator approval.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import h5py
import numpy as np

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sync.pipeline import write_sync_outputs


def _float_or_none(v):
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _is_true(v):
    if isinstance(v, (bool, int)) and not isinstance(v, str):
        return int(v) == 1
    return str(v).strip().lower() == "true"


def _stat(values):
    if not values:
        return {"n": 0, "min": None, "median": None, "max": None, "mean": None}
    a = np.asarray(values, dtype=float)
    return {
        "n": int(a.size), "min": float(np.min(a)), "median": float(np.median(a)),
        "max": float(np.max(a)), "mean": float(np.mean(a)),
    }


def capture_camera_only(
    camera: Any,
    out_dir: str | Path,
    *,
    frames: int = 10000,
    period_ms: float = 11.73,
    exposure_ms: float = 0.4,
    width: int = 1024,
    height: int = 1024,
    save_h5_all: bool = False,
    sample_count: int = 20,
    timing_only: bool = False,
    shutter: str = "global",
) -> dict:
    """Capture frames using only the camera and write camera-only sync files."""
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"output directory exists and is not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(frames))
    period_s = max(1e-6, float(period_ms) / 1000.0)
    exposure_s = max(1e-6, float(exposure_ms) / 1000.0)
    if timing_only and save_h5_all:
        raise ValueError("timing_only 与 save_h5_all 互斥：时间戳连续性与全帧落盘分开验证")
    h5_name = None
    if not timing_only:
        h5_name = "camera_only_test.h5" if save_h5_all else "samples.h5"
    h5_path = out / h5_name if h5_name else None
    if save_h5_all and not timing_only:
        need = int(n_frames) * int(width) * int(height) * 2
        free = shutil.disk_usage(out).free
        if free < need * 1.05 + 512 * 1024 * 1024:
            raise RuntimeError(
                f"磁盘空间不足: free={free}, estimated_need={need}, dir={out}"
            )

    errors: list[str] = []
    records: list[dict] = []
    samples: list[tuple[int, np.ndarray]] = []
    h5 = None
    dataset = None
    info_initial = None
    info_before = None
    info_configured = None
    configured_exposure_s = None
    configured_period_s = None
    roi_readback_ok = True
    image_shape_ok = True
    roi = {}
    try:
        info_initial = (
            dict(camera.metadata_info()) if hasattr(camera, "metadata_info") else {}
        )
        setter = getattr(camera, "set_shutter_mode", None)
        if not callable(setter):
            raise RuntimeError("相机不支持电子快门回读/切换，禁止开始仅相机验证")
        shutter_mode = setter(shutter)
        shutter_readback = camera.shutter_mode() if hasattr(camera, "shutter_mode") else shutter_mode
        if str(shutter_readback or "").strip().lower() != str(shutter).strip().lower():
            raise RuntimeError(
                f"电子快门回读不一致: 要求 {shutter!r}, 实际 {shutter_readback!r}"
            )
        if str(shutter).strip().lower() != "global":
            raise RuntimeError("仅相机现场入口要求 Global 快门")
        # Shutter changes can reconfigure readout; enable metadata afterwards.
        info = camera.metadata_info() if hasattr(camera, "metadata_info") else {}
        info = camera.set_metadata_enabled(True)
        info_before = dict(camera.metadata_info()) if hasattr(camera, "metadata_info") else dict(info)
        if not _is_true(info_before.get("metadata_enabled_readback")) or not _is_true(
            info_before.get("metadata_timestamp_readback")
        ):
            raise RuntimeError("MetadataEnable/MetadataTimestamp 回读失败")
        if hasattr(camera, "set_roi"):
            sensor_width = sensor_height = None
            if hasattr(camera, "info"):
                try:
                    cam_info = camera.info()
                    if isinstance(cam_info, dict):
                        sw = cam_info.get("width")
                        sh = cam_info.get("height")
                        if sw is not None and sh is not None:
                            sensor_width, sensor_height = int(sw), int(sh)
                except Exception:
                    sensor_width = sensor_height = None
            roi = camera.set_roi(int(width), int(height), 0, 0)
            if not isinstance(roi, dict):
                roi = {}
            try:
                roi_w = int(roi.get("width", width))
                roi_h = int(roi.get("height", height))
                roi_x0 = int(roi.get("x0", roi.get("left", 0)) or 0)
                roi_y0 = int(roi.get("y0", roi.get("top", 0)) or 0)
            except (TypeError, ValueError):
                roi_w, roi_h, roi_x0, roi_y0 = int(width), int(height), 0, 0
            if sensor_width and sensor_height:
                expected_left = max(
                    1, min(sensor_width // 2 - int(width) // 2
                           + 1, sensor_width - int(width) + 1)
                )
                expected_top = max(
                    1, min(sensor_height // 2 - int(height) // 2
                           + 1, sensor_height - int(height) + 1)
                )
                expected_x0, expected_y0 = expected_left - 1, expected_top - 1
            else:
                expected_x0, expected_y0 = 0, 0
            roi_readback_ok = bool(
                "width" in roi and "height" in roi
                and roi_w == int(width) and roi_h == int(height)
                and roi_x0 == expected_x0 and roi_y0 == expected_y0
            )
            if not roi_readback_ok:
                errors.append(
                    "roi_readback_mismatch:"
                    f"requested={int(width)}x{int(height)}@center,"
                    f"returned={roi_w}x{roi_h}@{roi_x0},{roi_y0},"
                    f"expected_offset={expected_x0},{expected_y0}"
                )
        else:
            roi = {}
            roi_w, roi_h = int(width), int(height)
            roi_readback_ok = False
            errors.append("roi_readback_unavailable")
        camera.set_ex_time(exposure_s)
        camera.set_frame_period(period_s)
        camera.reset_timing_session()
        camera.set_trigger_mode("continuous")
        # Re-read after ROI/exposure/period/trigger setup.  The pre-setup
        # metadata must never be written as if it were the configured state.
        info_configured = (
            dict(camera.metadata_info()) if hasattr(camera, "metadata_info") else {}
        )
        if not _is_true(info_configured.get("metadata_enabled_readback")) or not _is_true(
            info_configured.get("metadata_timestamp_readback")
        ):
            raise RuntimeError("配置后 MetadataEnable/MetadataTimestamp 回读失败")
        configured_exposure_s = _float_or_none(
            info_configured.get("exposure_time_readback_s")
        )
        if configured_exposure_s is None:
            raise RuntimeError("配置后缺少 ExposureTime 回读，禁止开始仅相机验证")
        if abs(configured_exposure_s - exposure_s) > max(2e-6, exposure_s * 0.02):
            raise RuntimeError(
                f"配置后曝光回读不一致: 请求 {exposure_s:g} s, 回读 {configured_exposure_s:g} s"
            )
        try:
            configured_period_s = float(camera.get_frame_period())
        except Exception as exc:
            raise RuntimeError(f"配置后帧周期读取失败: {exc}") from exc
        if not (configured_period_s > 0 and abs(configured_period_s - period_s) <= max(1e-5, period_s * 0.01)):
            raise RuntimeError(
                f"配置后帧周期不一致: 请求 {period_s:g} s, 回读 {configured_period_s:g} s"
            )
        if save_h5_all and not timing_only:
            h5 = h5py.File(h5_path, "w")
            dataset = h5.create_dataset(
                "data", shape=(0, roi_h, roi_w), maxshape=(None, roi_h, roi_w),
                dtype=np.uint16, chunks=(1, roi_h, roi_w),
            )
            h5.attrs["frame_index"] = "camera receive index"
            h5.attrs["unit"] = "uint16 ADU"
        image_shape = None
        t_wall0 = time.perf_counter()
        for i in range(n_frames):
            try:
                img = camera.read_newest_image()
                timing = getattr(camera, "last_timing", None)
                if not isinstance(timing, dict):
                    raise RuntimeError("camera.last_timing missing")
                img = np.asarray(img)
                if img.ndim != 2:
                    image_shape_ok = False
                    raise RuntimeError(f"unexpected image ndim: {img.shape}")
                image_shape = [int(img.shape[0]), int(img.shape[1])]
                if tuple(image_shape) != (roi_h, roi_w):
                    image_shape_ok = False
                    raise RuntimeError(
                        f"unexpected frame shape {tuple(image_shape)}, "
                        f"expected {(roi_h, roi_w)}"
                    )
                rec = {
                    "frame_index": int(timing["frame_index"]),
                    "camera_timestamp_ticks": int(timing["camera_timestamp_ticks"]),
                    "camera_timestamp_frequency": float(timing["camera_timestamp_frequency"]),
                    "host_perf_counter_ns": int(timing["host_perf_counter_ns"]),
                    "exposure_time_actual_s": float(timing["exposure_time_actual_s"]),
                    "frame_valid": bool(timing.get("frame_valid", True)),
                    "dropped_frame_flag": bool(timing.get("dropped_frame_flag", False)),
                    "status": "",
                    "segment": f"camera_only:{timing.get('segment', 0)}",
                    "saved_index": None,
                    "filename": "",
                }
                if save_h5_all and not timing_only:
                    if dataset is None:
                        raise RuntimeError("H5 dataset not initialized")
                    if img.shape != (roi_h, roi_w):
                        raise RuntimeError(f"unexpected frame shape {img.shape}, expected {(roi_h, roi_w)}")
                    row = int(dataset.shape[0])
                    dataset.resize(row + 1, axis=0)
                    dataset[row] = img.astype(np.uint16, copy=False)
                    rec["saved_index"] = row
                    rec["filename"] = f"{h5_name}#row={row}"
                elif not timing_only:
                    if len(samples) < max(0, int(sample_count)) and (
                        i == 0 or (i % max(1, n_frames // max(1, int(sample_count))) == 0)
                    ):
                        k = len(samples)
                        samples.append((int(timing["frame_index"]), img.astype(np.uint16, copy=True)))
                        rec["saved_index"] = k
                        rec["filename"] = f"{h5_name}#row={k}"
                records.append(rec)
            except Exception as exc:
                errors.append(f"capture_frame_{i}: {exc}")
                break
        elapsed = time.perf_counter() - t_wall0
        if h5 is not None:
            h5.attrs["camera_metadata"] = json.dumps(info_configured, ensure_ascii=False)
            h5.attrs["camera_metadata_initial"] = json.dumps(
                info_initial or {}, ensure_ascii=False
            )
            h5.close()
            h5 = None
        if not timing_only and not save_h5_all:
            with h5py.File(h5_path, "w") as f:
                d = f.create_dataset(
                    "data", shape=(len(samples), roi_h, roi_w),
                    dtype=np.uint16,
                )
                ticks = np.empty(len(samples), dtype=np.uint64)
                for k, (fi, img) in enumerate(samples):
                    d[k] = img
                    tick = next(
                        (r["camera_timestamp_ticks"] for r in records if r["frame_index"] == fi),
                        0,
                    )
                    ticks[k] = np.uint64(tick)
                f.create_dataset("camera_timestamp_ticks", data=ticks)
                f.create_dataset("frame_index", data=np.asarray([x[0] for x in samples], dtype=np.int64))
                f.attrs["note"] = "sample-only; all frame timings are in camera_frames.csv"
                f.attrs["camera_metadata"] = json.dumps(info_configured, ensure_ascii=False)
                f.attrs["camera_metadata_initial"] = json.dumps(
                    info_initial or {}, ensure_ascii=False
                )
        # Actual readback after setup / capture must be explicit.
        try:
            info_after = camera.metadata_info()
        except Exception as exc:
            info_after = {"readback_error": str(exc)}
            errors.append(f"metadata_info_after: {exc}")
        try:
            camera.stop_acquisition()
        except Exception as exc:
            errors.append(f"stop_acquisition: {exc}")
        tick_intervals = []
        continuity_violations = []
        interval_failures = []
        interval_failure_frames = set()
        expected_period = (
            float(configured_period_s) if configured_period_s is not None else float(period_s)
        )
        period_tolerance = max(50e-6, abs(expected_period) * 0.01)

        def _valid_frequency(value):
            try:
                f = float(value)
                return f if np.isfinite(f) and f > 0 else None
            except (TypeError, ValueError):
                return None

        frequencies = [
            _valid_frequency(r.get("camera_timestamp_frequency")) for r in records
        ]
        timestamp_frequency_ok = bool(
            records and all(f is not None for f in frequencies)
        )
        if timestamp_frequency_ok:
            f_min, f_max = min(frequencies), max(frequencies)
            timestamp_frequency_ok = abs(f_max - f_min) <= max(
                1e-6, abs(f_max) * 1e-9
            )
        timestamp_frequency_hz = (
            float(frequencies[0]) if timestamp_frequency_ok else None
        )
        comparable_intervals = 0
        max_interval_deviation_s = None
        max_interval_deviation_frames = None

        def record_interval_failure(a, b, reason, interval_s=None, deviation_s=None):
            entry = {
                "from_frame": a.get("frame_index"),
                "to_frame": b.get("frame_index"),
                "interval_s": interval_s,
                "expected_s": expected_period,
                "deviation_s": deviation_s,
                "tolerance_s": period_tolerance,
                "reason": reason,
            }
            continuity_violations.append(entry)
            interval_failures.append(dict(entry))
            for k in ("from_frame", "to_frame"):
                if entry.get(k) is not None:
                    interval_failure_frames.add(entry[k])

        for a, b in zip(records, records[1:]):
            fa = _valid_frequency(a.get("camera_timestamp_frequency"))
            fb = _valid_frequency(b.get("camera_timestamp_frequency"))
            if (
                not timestamp_frequency_ok
                or fa is None
                or fb is None
                or abs(fa - fb) > max(1e-6, abs(max(fa, fb)) * 1e-9)
            ):
                record_interval_failure(
                    a, b, "timestamp_frequency_invalid_or_inconsistent"
                )
                continue
            if str(a.get("segment") or "") != str(b.get("segment") or ""):
                record_interval_failure(a, b, "segment_changed")
                continue
            dt = (
                b["camera_timestamp_ticks"] - a["camera_timestamp_ticks"]
            ) / fa
            comparable_intervals += 1
            tick_intervals.append(dt)
            deviation = abs(dt - expected_period)
            if max_interval_deviation_s is None or deviation > max_interval_deviation_s:
                max_interval_deviation_s = deviation
                max_interval_deviation_frames = {
                    "from_frame": a.get("frame_index"),
                    "to_frame": b.get("frame_index"),
                }
            if dt <= 0:
                record_interval_failure(
                    a, b, "non_positive_interval", dt, deviation
                )
            elif deviation > period_tolerance:
                record_interval_failure(
                    a, b, "interval_deviation_exceeds_tolerance", dt, deviation
                )
        expected_intervals = max(0, len(records) - 1)
        interval_coverage_ok = bool(
            len(records) > 1 and comparable_intervals == expected_intervals
        )
        timestamp_continuity_ok = bool(
            interval_coverage_ok
            and timestamp_frequency_ok
            and not continuity_violations
        )
        valid = [r for r in records if r.get("frame_valid")]
        gaps = [r for r in records if r.get("dropped_frame_flag")]
        completed = len(records) == n_frames
        if not completed:
            errors.append(f"capture_incomplete:{len(records)}/{n_frames}")
        actual_period = None
        try:
            actual_period = float(camera.get_frame_period())
        except Exception:
            pass
        config = {
            "software_version": "1.4.40",
            "sync_mode": "camera_timestamp",
            "field_test_entry": "camera_only_no_xps_no_motion",
            "requested": {
                "frames": n_frames, "period_ms": period_ms,
                "exposure_ms": exposure_ms, "width": width, "height": height,
                "save_h5_all": bool(save_h5_all), "sample_count": int(sample_count),
                "timing_only": bool(timing_only), "shutter": shutter,
            },
            "roi_returned": roi,
            "roi_readback_ok": roi_readback_ok,
            "image_shape_ok": image_shape_ok,
            "camera_info_initial": info_initial,
            "camera_info_before": info_before,
            "camera_info_configured": info_configured,
            "camera_info_after": info_after,
            "configured_exposure_readback_s": configured_exposure_s,
            "configured_frame_period_s": configured_period_s,
            "actual_frame_period_s": actual_period,
            "actual_shutter_mode": shutter_readback,
            "image_shape": image_shape,
            "elapsed_capture_s": elapsed,
            "h5_file": h5_name,
            "continuity_violations": continuity_violations,
            "interval_failures": interval_failures,
            "errors": errors,
        }
        try:
            report = write_sync_outputs(
                out, mode="camera_timestamp", config=config,
                frames=records, nominal_frame_period_s=period_s,
                errors=errors,
                conclusion="camera_timestamp_field_capture",
            )
        except Exception as exc:
            errors.append(f"sync_write: {exc}")
            report = {"mode": "camera_timestamp", "errors": list(errors)}
        h5_metadata_verified = True
        if not timing_only:
            h5_metadata_verified = bool(
                h5_path is not None and h5_path.is_file()
                and configured_exposure_s is not None
            )
            if not h5_metadata_verified:
                errors.append("h5_metadata_not_verified")
        saved_frames = sum(1 for r in records if r.get("saved_index") is not None)
        all_saved_ok = True if not save_h5_all else (saved_frames == n_frames)
        validation_checks = {
            "capture_errors_clear": not errors,
            "capture_complete": completed,
            "roi_readback_ok": roi_readback_ok,
            "image_shape_ok": image_shape_ok,
            "timestamp_interval_coverage": interval_coverage_ok,
            "timestamp_frequency_ok": timestamp_frequency_ok,
            "timestamp_continuity_ok": timestamp_continuity_ok,
            "no_drop_flags": len(gaps) == 0,
            "timestamp_valid_all": len(valid) == len(records) and len(records) > 0,
            "configuration_readback_ok": True,
            "h5_metadata_verified": h5_metadata_verified,
            "all_requested_frames_saved": all_saved_ok,
        }
        validation_failures = [k for k, ok in validation_checks.items() if not ok]
        validation_passed = not validation_failures
        summary = {
            "schema": "camera_only_field_capture_v4",
            "out_dir": str(out.resolve()),
            "requested_frames": n_frames,
            "received_frames": len(records),
            "completed": completed,
            "timing_only": bool(timing_only),
            "shutter_mode": shutter_readback,
            "saved_frames": saved_frames,
            "all_requested_frames_saved": bool(save_h5_all) and saved_frames == n_frames,
            "timestamp_valid_frames": len(valid),
            "drop_flags": len(gaps),
            "period_actual_s": actual_period,
            "period_expected_s": expected_period,
            "period_tolerance_s": period_tolerance,
            "interval_count_expected": expected_intervals,
            "interval_count_comparable": comparable_intervals,
            "timestamp_frequency_hz": timestamp_frequency_hz,
            "timestamp_frequency_ok": timestamp_frequency_ok,
            "max_interval_deviation_s": max_interval_deviation_s,
            "max_interval_deviation_frames": max_interval_deviation_frames,
            "interval_failures": interval_failures,
            "failed_interval_frames": sorted(interval_failure_frames),
            "roi_returned": roi,
            "roi_readback_ok": roi_readback_ok,
            "image_shape_ok": image_shape_ok,
            "image_shape": image_shape,
            "configured_period_s": configured_period_s,
            "configured_exposure_readback_s": configured_exposure_s,
            "h5_metadata_verified": h5_metadata_verified,
            "camera_info_initial": info_initial,
            "camera_info_configured": info_configured,
            "camera_info_after": info_after,
            "tick_interval_s": _stat(tick_intervals),
            "continuity_violations": continuity_violations,
            "timestamp_continuity_ok": timestamp_continuity_ok,
            "validation_checks": validation_checks,
            "validation_failures": validation_failures,
            "validation_passed": validation_passed,
            "elapsed_capture_s": elapsed,
            "achieved_fps": (len(records) / elapsed) if elapsed > 0 else None,
            "h5_file": h5_name,
            "errors": errors,
            "sync_report": report,
            "safety": "camera only; no XPS/latch/motion/laser/external shutter configured",
        }
        (out / "capture_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return summary
    finally:
        if h5 is not None:
            try:
                h5.close()
            except Exception:
                pass


def exit_code_for_result(result) -> int:
    return 0 if (result.get("validation_passed") and not result.get("errors")) else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Camera-only timestamp field capture; no XPS/motion")
    ap.add_argument("--out", required=True, help="new local output directory")
    ap.add_argument("--frames", type=int, default=10000)
    ap.add_argument("--period-ms", type=float, default=11.73)
    ap.add_argument("--exposure-ms", type=float, default=0.4)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=1024)
    ap.add_argument("--serial", default=None, help="camera serial (optional)")
    ap.add_argument("--save-h5-all", action="store_true",
                    help="save all frames to HDF5 (check disk space first)")
    ap.add_argument("--timing-only", action="store_true",
                    help="no image/H5 saving; verify timestamp continuity only")
    ap.add_argument("--shutter", default="global", choices=["global"],
                    help="electronic shutter mode (Global verified by readback)")
    ap.add_argument("--sample-count", type=int, default=20)
    ap.add_argument("--cooling", action="store_true", help="enable sensor cooling (default off)")
    args = ap.parse_args(argv)
    from hardware.Andor.andor_camera import AndorCamera

    camera = None
    try:
        camera = AndorCamera(
            serial_number=args.serial,
            exposure_s=max(1e-6, args.exposure_ms / 1000.0),
            cooling=args.cooling,
        )
        result = capture_camera_only(
            camera, args.out, frames=args.frames, period_ms=args.period_ms,
            exposure_ms=args.exposure_ms, width=args.width, height=args.height,
            save_h5_all=args.save_h5_all, sample_count=args.sample_count,
            timing_only=args.timing_only, shutter=args.shutter,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return exit_code_for_result(result)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        if camera is not None:
            try:
                camera.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
