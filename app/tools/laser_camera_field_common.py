"""Shared helpers for offline-prepared laser/camera field scripts.

No function opens a device.  Callers must explicitly open the camera/laser and
must not save image arrays; only scalar frame statistics, timestamps, command
results and event markers are written.
"""
from __future__ import annotations

import csv
import json
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

FRAME_CSV_FIELDS = [
    "host_monotonic_ns",
    "host_wall_time_ns",
    "phase",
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
    "pixel_min",
    "pixel_max",
    "pixel_mean",
    "pixel_p99",
    "count_ge_500",
    "count_ge_1000",
    "count_ge_55000",
]


def require_new_output_dir(path: str | Path) -> Path:
    out = Path(path)
    if out.exists():
        if not out.is_dir():
            raise RuntimeError(f"output path is not a directory: {out}")
        if any(out.iterdir()):
            raise RuntimeError(f"output directory must be new/empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    return out


def configure_camera(
    camera: Any,
    *,
    shutter: str,
    exposure_ms: float,
    period_ms: float | None,
    width: int,
    height: int,
    offset_x: int,
    offset_y: int,
    metadata: bool = True,
) -> dict[str, Any]:
    """Configure an Andor camera for a no-image field script."""
    if exposure_ms <= 0 or not np.isfinite(exposure_ms):
        raise ValueError("exposure_ms must be positive and finite")
    if period_ms is not None and (period_ms <= 0 or not np.isfinite(period_ms)):
        raise ValueError("period_ms must be positive and finite")
    allowed = {str(x).lower() for x in camera.shutter_modes()}
    if str(shutter).lower() not in allowed:
        raise RuntimeError(f"shutter {shutter!r} unsupported; available={list(camera.shutter_modes())}")
    mode = camera.set_shutter_mode(str(shutter))
    shutter_readback = camera.shutter_mode()
    if str(shutter_readback).lower() != str(shutter).lower():
        raise RuntimeError(f"shutter readback mismatch: {shutter_readback!r} != {shutter!r}")
    roi = camera.set_roi(int(width), int(height), int(offset_x), int(offset_y))
    if int(roi.get("width", -1)) != int(width) or int(roi.get("height", -1)) != int(height):
        raise RuntimeError(f"ROI size mismatch: {roi}")
    exposure_s = float(exposure_ms) / 1000.0
    camera.set_ex_time(exposure_s)
    if period_ms is not None:
        camera.set_frame_period(float(period_ms) / 1000.0)
    camera.set_trigger_mode("continuous")
    info_mid = None
    if metadata:
        camera.set_metadata_enabled(True)
        info = camera.metadata_info()
        if not info.get("metadata_enabled_readback") or not info.get("metadata_timestamp_readback"):
            raise RuntimeError(f"per-frame metadata readback failed: {info}")
        exposure_readback = info.get("exposure_time_readback_s")
        if exposure_readback is None:
            raise RuntimeError("exposure readback missing")
        if abs(float(exposure_readback) - exposure_s) > max(2e-6, exposure_s * 0.02):
            raise RuntimeError(
                f"exposure readback mismatch: requested={exposure_s} readback={exposure_readback}"
            )
        info_mid = info
    camera.reset_timing_session()
    period_s = float(camera.get_frame_period())
    if period_ms is not None:
        period_requested = float(period_ms) / 1000.0
        if abs(period_s - period_requested) > max(1e-5, period_requested * 0.01):
            raise RuntimeError(
                f"frame-period readback mismatch: requested={period_requested} readback={period_s}"
            )
    return {
        "mode": mode,
        "shutter_readback": shutter_readback,
        "roi": dict(roi),
        "exposure_requested_s": exposure_s,
        "period_requested_s": (None if period_ms is None else float(period_ms) / 1000.0),
        "period_readback_s": period_s,
        "metadata_info": info_mid,
        "camera_info": camera.info() if hasattr(camera, "info") else None,
    }


def frame_row(
    camera: Any,
    image: np.ndarray,
    *,
    phase: str,
    host_monotonic_ns: int | None = None,
) -> dict[str, Any]:
    """Return one scalar-only frame row; image data is never retained."""
    timing = getattr(camera, "last_timing", None)
    if not isinstance(timing, dict):
        raise RuntimeError("per-frame metadata is missing (enable MetadataTimestamp first)")
    image = np.asarray(image)
    if image.ndim != 2:
        raise RuntimeError(f"unexpected image shape: {image.shape}")
    if "camera_timestamp_ticks" not in timing:
        raise RuntimeError("camera_timestamp_ticks missing from per-frame metadata")
    return {
        "host_monotonic_ns": int(host_monotonic_ns if host_monotonic_ns is not None else time.monotonic_ns()),
        "host_wall_time_ns": time.time_ns(),
        "phase": str(phase),
        "frame_index": timing.get("frame_index"),
        "camera_timestamp_ticks": timing.get("camera_timestamp_ticks"),
        "camera_timestamp_frequency": timing.get("camera_timestamp_frequency"),
        "camera_timestamp_s": timing.get("camera_timestamp_s"),
        "exposure_time_actual_s": timing.get("exposure_time_actual_s"),
        "frame_interval_s": timing.get("frame_interval_s"),
        "frame_valid": timing.get("frame_valid"),
        "dropped_frame_flag": timing.get("dropped_frame_flag"),
        "segment": timing.get("segment"),
        "width": int(image.shape[1]),
        "height": int(image.shape[0]),
        "pixel_min": int(image.min()),
        "pixel_max": int(image.max()),
        "pixel_mean": float(image.mean()),
        "pixel_p99": float(np.percentile(image, 99)),
        "count_ge_500": int((image >= 500).sum()),
        "count_ge_1000": int((image >= 1000).sum()),
        "count_ge_55000": int((image >= 55000).sum()),
    }


def write_frames_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with Path(path).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FRAME_CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def phase_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_phase: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_phase.setdefault(str(row.get("phase", "")), []).append(row)
    result: dict[str, Any] = {}
    for phase, entries in by_phase.items():
        means = [float(r["pixel_mean"]) for r in entries]
        maxima = [int(r["pixel_max"]) for r in entries]
        result[phase] = {
            "frames": len(entries),
            "mean_avg": round(sum(means) / len(means), 3),
            "mean_min": min(means),
            "mean_max": max(means),
            "pixel_max": max(maxima),
            "host_first_ns": entries[0]["host_monotonic_ns"],
            "host_last_ns": entries[-1]["host_monotonic_ns"],
        }
    return result


def capture_for(camera: Any, seconds: float, phase: str, rows: list[dict[str, Any]]) -> int:
    """Synchronously capture scalar rows for a wall-clock window."""
    end = time.monotonic() + max(0.0, float(seconds))
    count = 0
    while time.monotonic() < end:
        image = camera.read_newest_image()
        host_ns = time.monotonic_ns()
        rows.append(frame_row(camera, image, phase=phase, host_monotonic_ns=host_ns))
        count += 1
    return count


def write_json(path: Path, payload: dict[str, Any]) -> None:
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def transaction_summary(tx: dict[str, Any] | None) -> dict[str, Any] | None:
    """JSON-friendly laser on/off transaction including with per-query times."""
    if not tx:
        return None
    return {
        "action": tx.get("action"),
        "target_state": tx.get("target_state"),
        "cache_cleared": tx.get("cache_cleared"),
        "command_sent": tx.get("command_sent"),
        "command_attempts": tx.get("command_attempts"),
        "command_errors": tx.get("command_errors"),
        "verified": tx.get("verified"),
        "confirmed": tx.get("confirmed"),
        "stable_state": tx.get("stable_state"),
        "last_observed_state": tx.get("last_observed_state"),
        "elapsed_s": tx.get("elapsed_s"),
        "command_responses": [
            {
                "attempt": c.get("attempt"),
                "state_after_command": c.get("state_after_command"),
                "power_after_command": c.get("power_after_command"),
                "at_s": c.get("at_s"),
                "frames": c.get("frames"),
            }
            for c in tx.get("command_responses", [])
        ],
        "status_queries": [
            {
                "attempt": q.get("attempt"),
                "query": q.get("query"),
                "state": q.get("state"),
                "power": q.get("power"),
                "at_s": q.get("at_s"),
                "parse": q.get("parse"),
                "frames": q.get("frames"),
            }
            for q in tx.get("status_queries", [])
        ],
        "final_serial_state": tx.get("final_serial_state"),
    }


def power_transaction_summary(tx: dict[str, Any] | None) -> dict[str, Any] | None:
    if not tx:
        return None
    return {
        "requested": tx.get("requested"),
        "command_sent": tx.get("command_sent"),
        "command_errors": tx.get("command_errors"),
        "readback": tx.get("readback"),
        "readback_valid": tx.get("readback_valid"),
        "readback_matches_request": tx.get("readback_matches_request"),
        "power": tx.get("power"),
        "power_requested": tx.get("power_requested"),
        "power_query_valid": tx.get("power_query_valid"),
        "elapsed_s": tx.get("elapsed_s"),
        "frames": tx.get("frames"),
        "response_parse": tx.get("response_parse"),
    }


class BackgroundFrameCapture:
    """Continuously read and summarize frames in one thread; never save images."""

    def __init__(self, camera: Any):
        self.camera = camera
        self.rows: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._phase = "capture"
        self._thread: threading.Thread | None = None

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = str(phase)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="field-frame-capture", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                image = self.camera.read_newest_image()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(f"read_newest_image: {type(exc).__name__}: {exc}")
                break
            host_ns = time.monotonic_ns()
            with self._lock:
                phase = self._phase
            try:
                row = frame_row(self.camera, image, phase=phase, host_monotonic_ns=host_ns)
            except Exception as exc:  # noqa: BLE001
                self.errors.append(f"frame_row: {type(exc).__name__}: {exc}")
                break
            with self._lock:
                self.rows.append(row)

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.rows)
