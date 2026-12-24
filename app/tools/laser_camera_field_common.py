"""Shared helpers for offline-prepared laser/camera field scripts.

No function opens a device.  Callers must explicitly open the camera/laser and
must not save image arrays; only scalar frame statistics, timestamps, command
results and event markers are written.

Time helpers distinguish total budget, continuous-on authorization and the
cleanup reserve (zero + off + confirmation).  Preflight must happen before an
operation; cleanup functions themselves never require time-budget headroom.
Power confirmations reject any batch containing checksum-invalid power frames.
"""
from __future__ import annotations

import csv
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

# Agreed normal power ladder for these ZYLA/SC-5 field experiments.
APPROVED_RAMP_LEVELS = (0, 30, 50, 80, 100)
MIN_REPEAT_CYCLES = 3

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


class DeadlineExceeded(RuntimeError):
    """Raised when a prepared field sequence exceeds its total time budget."""


class DeadlineReserveExceeded(DeadlineExceeded):
    """Raised before starting an operation if its cleanup reserve cannot fit."""


def _validate_duration(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}"
        ) from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}"
        )
    return seconds


def monotonic_ns() -> int:
    fn = getattr(time, "monotonic_ns", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            pass
    return int(float(time.monotonic()) * 1e9)


def wall_ns() -> int:
    fn = getattr(time, "time_ns", None)
    if callable(fn):
        try:
            return int(fn())
        except Exception:
            pass
    wall = getattr(time, "time", None)
    if callable(wall):
        try:
            return int(float(wall()) * 1e9)
        except Exception:
            pass
    return 0


class Deadline:
    """Wall-clock budget checked around every serial/stage operation.

    ``require()`` checks that a complete operation plus its cleanup reserve
    fits before the operation starts; ``sleep()`` never shortens the requested
    duration to fit.
    """

    def __init__(self, max_total_s: float):
        if isinstance(max_total_s, bool):
            raise ValueError("max_total_s must be a finite positive number")
        try:
            limit = float(max_total_s)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_total_s must be a finite positive number") from exc
        if not math.isfinite(limit) or limit <= 0:
            raise ValueError(f"max_total_s must be finite and positive, got {max_total_s!r}")
        self.limit_s = limit
        self.start_s = float(time.monotonic())
        self.end_s = self.start_s + self.limit_s

    def elapsed_s(self) -> float:
        return max(0.0, float(time.monotonic()) - self.start_s)

    def remaining_s(self) -> float:
        return self.end_s - float(time.monotonic())

    def check(self, stage: str) -> None:
        remaining = self.remaining_s()
        if remaining <= 0:
            raise DeadlineExceeded(
                f"max-total-s={self.limit_s:g} exceeded at {stage} "
                f"(elapsed={self.elapsed_s():.3f}s)"
            )

    def require(self, seconds: float, stage: str,
                reserve_s: float = 0.0) -> None:
        """Require a full operation plus its cleanup reserve before starting."""
        need = _validate_duration(seconds, "operation seconds")
        reserve = _validate_duration(reserve_s, "cleanup reserve seconds")
        remaining = self.remaining_s()
        required = need + reserve
        if remaining < required:
            raise DeadlineReserveExceeded(
                f"insufficient max-total-s time at {stage}: need "
                f"{need:.3f}s operation + {reserve:.3f}s cleanup reserve, "
                f"remaining={remaining:.3f}s (limit={self.limit_s:g}s)"
            )

    def sleep(self, seconds: float, stage: str,
              reserve_s: float = 0.0) -> None:
        seconds = _validate_duration(seconds, "sleep seconds")
        reserve = _validate_duration(reserve_s, "cleanup reserve seconds")
        self.require(seconds, stage, reserve_s=reserve)
        if seconds > 0:
            time.sleep(seconds)
        self.check(stage)


def require_finite(name: str, value: Any, *, minimum: float | None = None,
                   maximum: float | None = None, allow_minimum: bool = True) -> float:
    """Return float(value), rejecting NaN/Inf and out-of-range values."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None:
        if allow_minimum and number < minimum:
            raise ValueError(f"{name} must be >= {minimum:g}, got {value!r}")
        if not allow_minimum and number <= minimum:
            raise ValueError(f"{name} must be > {minimum:g}, got {value!r}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name} must be <= {maximum:g}, got {value!r}")
    return number


class OnTimeExceeded(RuntimeError):
    """Raised when a laser-on episode exceeds the separate on-time limit."""


class OnTimeReserveExceeded(OnTimeExceeded):
    """Raised before an operation if it cannot fit while preserving off time."""


class OnTimeGuard:
    """Track and bound continuous laser-on episodes separately from total run time.

    ``require()`` ensures an operation plus the off/confirmation reserve fits
    in the current episode before the operation begins.  If an off call is not
    confirmed, callers must mark actual on-duration unknown rather than treating
    the host timer stop as physical light-off.
    """

    def __init__(self, max_on_s: float):
        self.limit_s = require_finite("max_on_s", max_on_s, minimum=0.0,
                                      allow_minimum=False)
        self.active_start_s: float | None = None
        self.active_label: str | None = None
        self.total_s = 0.0
        self.max_episode_s = 0.0
        self.episodes: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return self.active_start_s is not None

    def start(self, label: str) -> None:
        if self.active:
            raise RuntimeError(f"laser-on guard already active: {self.active_label}")
        self.active_start_s = float(time.monotonic())
        self.active_label = str(label)
        self.check("on-time episode start")

    def elapsed_s(self) -> float:
        if not self.active or self.active_start_s is None:
            return 0.0
        return max(0.0, float(time.monotonic()) - self.active_start_s)

    def remaining_s(self) -> float | None:
        if not self.active:
            return None
        return self.limit_s - self.elapsed_s()

    def require(self, seconds: float, stage: str,
                reserve_s: float = 0.0) -> None:
        """Require operation + reserve to fit inside the current active episode."""
        need = _validate_duration(seconds, "operation seconds")
        reserve = _validate_duration(reserve_s, "cleanup reserve seconds")
        if not self.active:
            return
        remaining = self.remaining_s()
        if remaining is None:
            return
        required = need + reserve
        if remaining < required:
            raise OnTimeReserveExceeded(
                f"insufficient continuous-on time during {self.active_label} at "
                f"{stage}: need {need:.3f}s operation + {reserve:.3f}s cleanup "
                f"reserve, remaining={remaining:.3f}s (limit={self.limit_s:g}s)"
            )

    def check(self, stage: str) -> None:
        if not self.active:
            return
        elapsed = self.elapsed_s()
        if elapsed > self.limit_s:
            raise OnTimeExceeded(
                f"max-on-s={self.limit_s:g} exceeded during {self.active_label} "
                f"at {stage} (elapsed_on={elapsed:.3f}s)"
            )

    def stop(self) -> float:
        if not self.active or self.active_start_s is None:
            return 0.0
        elapsed = self.elapsed_s()
        self.total_s += elapsed
        self.max_episode_s = max(self.max_episode_s, elapsed)
        self.episodes.append({
            "label": self.active_label,
            "elapsed_s": round(elapsed, 6),
            "limit_s": self.limit_s,
        })
        self.active_start_s = None
        self.active_label = None
        return elapsed

    def snapshot(self) -> dict[str, Any]:
        return {
            "limit_s": self.limit_s,
            "active": self.active,
            "active_elapsed_s": round(self.elapsed_s(), 6) if self.active else 0.0,
            "total_s": round(self.total_s, 6),
            "max_episode_s": round(self.max_episode_s, 6),
            "episodes": list(self.episodes),
            "within_limit": bool(
                self.max_episode_s <= self.limit_s
                and (not self.active or self.elapsed_s() <= self.limit_s)
            ),
        }


def require_operation_window(
    deadline: Any,
    on_guard: OnTimeGuard | None,
    seconds: float,
    stage: str,
    cleanup_reserve_s: float = 0.0,
) -> None:
    """Require an operation to fit both limits while preserving cleanup time.

    A timeout here must abort *before* starting the operation; callers then
    enter their normal shutdown path.  Cleanup itself must not use this helper.
    """
    need = _validate_duration(seconds, "operation seconds")
    reserve = _validate_duration(cleanup_reserve_s, "cleanup reserve seconds")
    if deadline is not None:
        require_fn = getattr(deadline, "require", None)
        if callable(require_fn):
            require_fn(need, stage, reserve_s=reserve)
        else:
            remaining_fn = getattr(deadline, "remaining_s", None)
            remaining = None
            if callable(remaining_fn):
                try:
                    remaining = float(remaining_fn())
                except Exception:  # noqa: BLE001
                    remaining = None
            if remaining is not None and remaining < need + reserve:
                raise DeadlineReserveExceeded(
                    f"insufficient max-total-s time at {stage}: need "
                    f"{need:.3f}s operation + {reserve:.3f}s cleanup reserve, "
                    f"remaining={remaining:.3f}s"
                )
            deadline.check(stage)
    if on_guard is not None:
        guard_require = getattr(on_guard, "require", None)
        if callable(guard_require):
            guard_require(need, stage, reserve_s=reserve)
        else:
            on_guard.check(stage)


def power_transaction_invalid_frames(transaction: Any) -> list[str]:
    """Return raw invalid power-frame diagnostics from one transaction."""
    if not isinstance(transaction, dict):
        return []
    parsed = transaction.get("response_parse")
    if not isinstance(parsed, dict):
        return []
    invalid = parsed.get("invalid_power_frames")
    if not isinstance(invalid, list):
        return []
    return [str(frame) for frame in invalid]


def power_transaction_power_batch_clean(transaction: Any) -> bool:
    """A power confirmation batch is usable only without invalid/conflict frames."""
    if not isinstance(transaction, dict):
        return True
    if transaction.get("power_batch_invalid") is True:
        return False
    if power_transaction_invalid_frames(transaction):
        return False
    parsed = transaction.get("response_parse")
    if isinstance(parsed, dict) and parsed.get("power_conflict"):
        return False
    return True


def assess_actual_on_duration(
    on_time_snapshot: dict[str, Any],
    on_records: list[Any] | None,
    off_attempts: list[Any] | None,
    *,
    final_cleanup: Any = None,
    final_cleanup_required: bool = False,
) -> dict[str, Any]:
    """Mark actual on-duration unknown when any state/off confirmation is missing.

    Even when confirmed, ``on_time_snapshot`` is delimited by host Python call
    boundaries (not physical serial transmit or optical off instants).  An
    unconfirmed off call means the laser may have remained on after the host
    timer stopped, so no numeric actual duration is reported.
    """
    on_unconfirmed = [
        str(r.get("label") or f"on_{i}")
        for i, r in enumerate(on_records or [])
        if not (isinstance(r, dict) and r.get("confirmed"))
    ]
    off_gaps: list[str] = []
    for i, r in enumerate(off_attempts or []):
        if not isinstance(r, dict):
            off_gaps.append(f"off_attempt_{i}_missing")
        elif not r.get("off_confirmed"):
            off_gaps.append(str(r.get("label") or f"off_attempt_{i}"))
    if final_cleanup_required and final_cleanup is None:
        off_gaps.append("final_cleanup_missing")
    known = bool(not on_unconfirmed and not off_gaps)
    max_episode = on_time_snapshot.get("max_episode_s")
    total = on_time_snapshot.get("total_s")
    note = (
        "host call-boundary episode timing, not physical laser-on/off instants"
    )
    if on_unconfirmed:
        note += (
            "; actual duration unknown because on-state confirmation missing for "
            + ", ".join(on_unconfirmed)
        )
    if off_gaps:
        note += (
            "; actual duration unknown beyond confirmation because laser_off/zero "
            "confirmation missing for " + ", ".join(off_gaps)
        )
    return {
        "actual_laser_on_duration_known": known,
        "actual_laser_on_duration_s": (max_episode if known else None),
        "actual_laser_total_on_s": (total if known else None),
        "laser_off_confirmation_gaps": list(off_gaps),
        "on_state_unconfirmed_labels": list(on_unconfirmed),
        "actual_laser_on_duration_note": note,
    }


def power_readback_confirms(lc: Any, expected: int) -> bool:
    if not bool(
        getattr(lc, "power_query_valid", False)
        and getattr(lc, "power", None) == int(expected)
        and getattr(lc, "power_requested", None) == int(expected)
    ):
        return False
    tx = getattr(lc, "last_power_transaction", None)
    if isinstance(tx, dict):
        if not power_transaction_power_batch_clean(tx):
            return False
        if tx.get("readback_valid") is False:
            return False
        if tx.get("readback_matches_request") is False:
            return False
        requested = tx.get("requested")
        if requested is not None and requested != int(expected):
            return False
    return True


def verify_fresh_zero_after_on(lc: Any, deadline: Deadline, label: str) -> dict[str, Any]:
    """Require a NEW valid, conflict-free 0% power transaction after laser-on.

    The device protocol carried by this controller returns power readback from
    a CMD_POWER transaction.  This helper therefore sends one explicit 0%
    power command after the on-state confirmation has completed, clears the
    reliance on the pre-on cache, and verifies that a new transaction with a
    new read timestamp and valid 0% readback was committed.
    """
    deadline.check(f"before post-on fresh 0% readback {label}")
    before_tx = getattr(lc, "last_power_transaction", None)
    before_read_at = getattr(lc, "power_read_at_monotonic", None)
    requested_ns = monotonic_ns()
    error = None
    try:
        lc.set_power(0)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    returned_ns = monotonic_ns()
    deadline.check(f"after post-on fresh 0% readback {label}")
    tx = getattr(lc, "last_power_transaction", None)
    tx_dict = tx if isinstance(tx, dict) else {}
    parse = tx_dict.get("response_parse")
    parse = parse if isinstance(parse, dict) else {}
    raw_power_values = parse.get("power_values")
    power_values = raw_power_values if isinstance(raw_power_values, list) else []
    raw_invalid = parse.get("invalid_power_frames")
    invalid_power_frames = (
        [str(v) for v in raw_invalid] if isinstance(raw_invalid, list) else []
    )
    invalid_power_batch = bool(
        invalid_power_frames or tx_dict.get("power_batch_invalid") is True
    )
    read_at = getattr(lc, "power_read_at_monotonic", None)
    fresh_transaction = bool(tx is not None and tx is not before_tx)
    read_changed = bool(read_at is not None and read_at != before_read_at)
    requested_zero = tx_dict.get("requested") == 0
    readback_valid = bool(tx_dict.get("readback_valid"))
    readback_zero = tx_dict.get("readback") == 0
    tx_match = tx_dict.get("readback_matches_request") is True
    power_conflict = bool(parse.get("power_conflict"))
    all_valid_values_zero = bool(power_values) and all(v == 0 for v in power_values)
    public_zero = power_readback_confirms(lc, 0)
    zero_confirmed = bool(
        error is None
        and fresh_transaction
        and read_changed
        and requested_zero
        and readback_valid
        and readback_zero
        and tx_match
        and not power_conflict
        and not invalid_power_batch
        and all_valid_values_zero
        and public_zero
    )
    try:
        tx_summary = power_transaction_summary(tx)
    except Exception as exc:  # noqa: BLE001
        tx_summary = {"serialization_error": f"{type(exc).__name__}: {exc}"}
    return {
        "label": label,
        "process": "post_on_fresh_power_zero_readback",
        "requested_ns": requested_ns,
        "returned_ns": returned_ns,
        "fresh_transaction": fresh_transaction,
        "read_timestamp_changed": read_changed,
        "previous_read_at_monotonic": before_read_at,
        "new_read_at_monotonic": read_at,
        "power_read_at_wall": getattr(lc, "power_read_at_wall", None),
        "requested": tx_dict.get("requested"),
        "command_sent": tx_dict.get("command_sent"),
        "readback_valid": readback_valid,
        "readback": tx_dict.get("readback"),
        "readback_matches_request": tx_dict.get("readback_matches_request"),
        "power_values": list(power_values),
        "invalid_power_frames": list(invalid_power_frames),
        "invalid_power_frame_count": len(invalid_power_frames),
        "power_batch_invalid": invalid_power_batch,
        "power_conflict": power_conflict,
        "power": getattr(lc, "power", None),
        "power_requested": getattr(lc, "power_requested", None),
        "power_query_valid": bool(getattr(lc, "power_query_valid", False)),
        "zero_confirmed": zero_confirmed,
        "error": error,
        "transaction": tx_summary,
        "timing_note": (
            "fresh power transaction requested after on-state confirmation; "
            "timestamps are host call boundaries, not serial transmit/physical "
            "power-change instants"
        ),
    }


def laser_on_with_fresh_zero(lc: Any, deadline: Deadline, label: str) -> dict[str, Any]:
    """Command ON, confirm state, then immediately require a fresh 0% readback."""
    deadline.check(f"before {label}")
    on_requested_ns = monotonic_ns()
    on_error = None
    on_ok = False
    try:
        on_ok = bool(lc.laser_on(verify=True))
    except Exception as exc:  # noqa: BLE001
        on_error = f"{type(exc).__name__}: {exc}"
    on_returned_ns = monotonic_ns()
    try:
        on_tx = transaction_summary(getattr(lc, "last_transaction", None))
    except Exception as exc:  # noqa: BLE001
        on_tx = {"serialization_error": f"{type(exc).__name__}: {exc}"}
    record = {
        "label": label,
        "process": "laser_on_then_fresh_zero",
        "confirmed": bool(on_ok),
        "on_error": on_error,
        "requested_ns": on_requested_ns,
        "returned_ns": on_returned_ns,
        "transaction": on_tx,
        "fresh_zero": None,
        "power_zero_readback_confirmed": False,
    }
    if not on_ok:
        record["fresh_zero_skipped_reason"] = "laser_on state not confirmed"
        return record
    deadline.check(f"after {label} state confirmation")
    fresh = verify_fresh_zero_after_on(lc, deadline, label)
    record["fresh_zero"] = fresh
    record["power_zero_readback_confirmed"] = bool(fresh["zero_confirmed"])
    return record


def independent_off(lc: Any, label: str) -> dict[str, Any]:
    """Attempt power-zero and the laser-off command independently.

    A power-zero exception or confirmation failure never suppresses the off
    command.  Serialization of transactions happens only after both commands
    were attempted, and is itself guarded, so logging cannot block the safety
    action.  Callers must inspect both confirmation fields.
    """
    zero_error = None
    off_error = None
    zero_ok = False
    off_ok = False
    zero_requested_ns = monotonic_ns()
    zero_requested_wall_ns = wall_ns()
    try:
        lc.set_power(0)
    except Exception as exc:  # noqa: BLE001
        zero_error = f"{type(exc).__name__}: {exc}"
    zero_returned_ns = monotonic_ns()
    zero_returned_wall_ns = wall_ns()
    if zero_error is None:
        zero_ok = power_readback_confirms(lc, 0)
    off_requested_ns = monotonic_ns()
    off_requested_wall_ns = wall_ns()
    try:
        off_ok = bool(lc.laser_off(verify=True))
    except Exception as exc:  # noqa: BLE001
        off_error = f"{type(exc).__name__}: {exc}"
    off_returned_ns = monotonic_ns()
    off_returned_wall_ns = wall_ns()

    def _safe_summary(fn, tx):
        try:
            return fn(tx)
        except Exception as exc:  # noqa: BLE001
            return {"serialization_error": f"{type(exc).__name__}: {exc}"}

    power_tx = _safe_summary(
        power_transaction_summary,
        getattr(lc, "last_power_transaction", None),
    )
    off_tx = _safe_summary(
        transaction_summary,
        getattr(lc, "last_transaction", None),
    )
    return {
        "label": label,
        "process": "power_zero_then_laser_off",
        "timing_scope": (
            "host monotonic/wall call boundaries: zero request boundary, then "
            "off-call boundary after the zero attempt; these are NOT actual "
            "serial transmit times or physical light-off instants"
        ),
        "zero_requested_ns": zero_requested_ns,
        "zero_requested_wall_ns": zero_requested_wall_ns,
        "zero_returned_ns": zero_returned_ns,
        "zero_returned_wall_ns": zero_returned_wall_ns,
        "zero_confirmed": bool(zero_ok),
        "zero_error": zero_error,
        "off_requested_ns": off_requested_ns,
        "off_requested_wall_ns": off_requested_wall_ns,
        "off_returned_ns": off_returned_ns,
        "off_returned_wall_ns": off_returned_wall_ns,
        "off_confirmed": bool(off_ok),
        "off_error": off_error,
        "both_confirmed": bool(zero_ok and off_ok),
        "power_transaction": power_tx,
        "off_transaction": off_tx,
    }


def parse_ramp_levels(text: str) -> list[int]:
    values: list[int] = []
    for part in str(text).replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            numeric = float(part)
        except ValueError as exc:
            raise ValueError(f"ramp level is not numeric: {part!r}") from exc
        if not math.isfinite(numeric):
            raise ValueError(f"ramp level must be finite: {part!r}")
        value = int(round(numeric))
        if value < 0 or value > 100:
            raise ValueError(f"ramp level outside 0..100: {part}")
        if value not in values:
            values.append(value)
    if 0 not in values:
        values.append(0)
    return sorted(values)


def validate_ramp_ladder(ladder: list[int], target: float) -> None:
    """Reject custom ladders that skip the agreed intermediate levels."""
    target_i = int(round(float(target)))
    required = [
        level for level in APPROVED_RAMP_LEVELS
        if 0 < int(level) < target_i
    ]
    missing = [level for level in required if int(level) not in {int(v) for v in ladder}]
    if missing:
        raise ValueError(
            "custom ramp levels must include the agreed intermediate ladder "
            f"{required} below target {target_i}%; missing={missing}"
        )


def ramp_up_levels(target: float, ladder: list[int]) -> list[int]:
    target_i = int(round(float(target)))
    levels = sorted({int(v) for v in ladder if 0 < int(v) < target_i})
    return levels + [target_i]


def ramp_down_levels(target: float, ladder: list[int]) -> list[int]:
    target_i = int(round(float(target)))
    levels = sorted({int(v) for v in ladder if 0 < int(v) < target_i}, reverse=True)
    return levels + [0]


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
    info_fn = getattr(camera, "info", None)
    try:
        camera_info = info_fn() if callable(info_fn) else {}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"cannot read camera info for ROI position validation: {exc}") from exc
    full_w = int(camera_info.get("width") or 0)
    full_h = int(camera_info.get("height") or 0)
    if full_w <= 0 or full_h <= 0:
        raise RuntimeError(
            "camera info lacks full sensor width/height; cannot validate ROI absolute origin"
        )
    roi = camera.set_roi(int(width), int(height), int(offset_x), int(offset_y))
    if not isinstance(roi, dict):
        raise RuntimeError(f"ROI result is not a geometry dict: {roi!r}")
    actual_w = int(roi.get("width", -1))
    actual_h = int(roi.get("height", -1))
    if actual_w != int(width) or actual_h != int(height):
        raise RuntimeError(f"ROI size mismatch: {roi}")
    if "x0" not in roi or "y0" not in roi:
        raise RuntimeError(f"ROI result lacks absolute x0/y0: {roi}")
    # set_roi offsets are relative to the full-frame center.  Compute the
    # expected absolute origin with the same integer rule and refuse silent
    # clamping (which would move the optical field without telling the user).
    center_x0 = full_w // 2 - actual_w // 2
    center_y0 = full_h // 2 - actual_h // 2
    expected_x0 = full_w // 2 + int(offset_x) - actual_w // 2
    expected_y0 = full_h // 2 + int(offset_y) - actual_h // 2
    if expected_x0 < 0 or expected_y0 < 0 or expected_x0 + actual_w > full_w or expected_y0 + actual_h > full_h:
        raise RuntimeError(
            "ROI offset is outside the full sensor: "
            f"full={full_w}x{full_h} size={actual_w}x{actual_h} "
            f"offset=({offset_x},{offset_y}) expected_origin=({expected_x0},{expected_y0})"
        )
    actual_x0 = int(roi["x0"])
    actual_y0 = int(roi["y0"])
    if actual_x0 != expected_x0 or actual_y0 != expected_y0:
        raise RuntimeError(
            "ROI absolute origin mismatch: "
            f"requested offset=({offset_x},{offset_y}) expected=({expected_x0},{expected_y0}) "
            f"actual=({actual_x0},{actual_y0}) center_baseline=({center_x0},{center_y0})"
        )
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
        "roi_validation": {
            "full_width": full_w,
            "full_height": full_h,
            "requested_width": actual_w,
            "requested_height": actual_h,
            "offset_x": int(offset_x),
            "offset_y": int(offset_y),
            "center_baseline_x0": center_x0,
            "center_baseline_y0": center_y0,
            "expected_x0": expected_x0,
            "expected_y0": expected_y0,
            "actual_x0": actual_x0,
            "actual_y0": actual_y0,
            "offset_from_center_x": actual_x0 - center_x0,
            "offset_from_center_y": actual_y0 - center_y0,
            "valid": True,
        },
        "exposure_requested_s": exposure_s,
        "period_requested_s": (None if period_ms is None else float(period_ms) / 1000.0),
        "period_readback_s": period_s,
        "metadata_info": info_mid,
        "camera_info": camera_info or None,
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


def write_frames_csv(
    path: Path,
    rows: list[dict[str, Any]],
    fieldnames: list[str] | tuple[str, ...] | None = None,
) -> None:
    fields = FRAME_CSV_FIELDS if fieldnames is None else list(fieldnames)
    with Path(path).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def phase_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_phase: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_phase.setdefault(str(row.get("phase", "")), []).append(row)
    result: dict[str, Any] = {}
    for phase, entries in by_phase.items():
        def _optional_values(key: str) -> list[float]:
            values = []
            for entry in entries:
                value = entry.get(key)
                if value is None:
                    continue
                try:
                    values.append(float(value))
                except (TypeError, ValueError):
                    continue
            return values

        means = _optional_values("pixel_mean")
        maxima = _optional_values("pixel_max")
        p99s = _optional_values("pixel_p99")
        ge500 = _optional_values("count_ge_500")
        ge1000 = _optional_values("count_ge_1000")
        ge55000 = _optional_values("count_ge_55000")
        host_key = (
            "host_perf_counter_ns"
            if any("host_perf_counter_ns" in r for r in entries)
            else "host_monotonic_ns"
        )
        host_first = entries[0].get(host_key)
        host_last = entries[-1].get(host_key)
        summary = {
            "frames": len(entries),
            "mean_avg": (round(sum(means) / len(means), 3) if means else None),
            "mean_min": (min(means) if means else None),
            "mean_max": (max(means) if means else None),
            "pixel_max": (int(max(maxima)) if maxima else None),
            "host_first_ns": host_first,
            "host_last_ns": host_last,
            "pixel_p99_avg": (round(sum(p99s) / len(p99s), 3) if p99s else None),
            "pixel_p99_max": (max(p99s) if p99s else None),
            "count_ge_500_avg": (
                round(sum(ge500) / len(ge500), 3) if ge500 else None
            ),
            "count_ge_500_max": (int(max(ge500)) if ge500 else None),
            "count_ge_1000_avg": (
                round(sum(ge1000) / len(ge1000), 3) if ge1000 else None
            ),
            "count_ge_1000_max": (int(max(ge1000)) if ge1000 else None),
            "count_ge_55000_avg": (
                round(sum(ge55000) / len(ge55000), 3) if ge55000 else None
            ),
            "count_ge_55000_max": (int(max(ge55000)) if ge55000 else None),
        }
        result[phase] = summary
    return result


def capture_for(
    camera: Any,
    seconds: float,
    phase: str,
    rows: list[dict[str, Any]],
    deadline: Deadline | None = None,
    on_guard: "OnTimeGuard | None" = None,
    cleanup_reserve_s: float = 0.0,
) -> int:
    """Synchronously capture scalar rows for a wall-clock window.

    A full-window preflight runs before any wait/frame read; each blocking
    frame read then checks that the cleanup reserve remains intact.  The
    reserved cleanup itself is performed by callers without this helper.
    """
    duration = _validate_duration(seconds, "capture seconds")
    reserve = _validate_duration(cleanup_reserve_s, "cleanup reserve seconds")
    if deadline is not None or on_guard is not None:
        require_operation_window(
            deadline, on_guard, duration, f"capture {phase}",
            cleanup_reserve_s=reserve,
        )
    end = time.monotonic() + max(0.0, duration)
    count = 0
    while True:
        if deadline is not None or on_guard is not None:
            require_operation_window(
                deadline, on_guard, 0.0, f"capture {phase}",
                cleanup_reserve_s=reserve,
            )
        if time.monotonic() >= end:
            break
        image = camera.read_newest_image()
        if deadline is not None or on_guard is not None:
            require_operation_window(
                deadline, on_guard, 0.0, f"capture {phase} read",
                cleanup_reserve_s=reserve,
            )
        host_ns = monotonic_ns()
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
    invalid = power_transaction_invalid_frames(tx)
    return {
        "requested": tx.get("requested"),
        "command_sent": tx.get("command_sent"),
        "command_errors": tx.get("command_errors"),
        "readback": tx.get("readback"),
        "readback_valid": tx.get("readback_valid"),
        "readback_matches_request": tx.get("readback_matches_request"),
        "readback_rejected_reason": tx.get("readback_rejected_reason"),
        "invalid_power_frame_count": len(invalid),
        "power_batch_invalid": bool(invalid or (
            isinstance(tx.get("response_parse"), dict)
            and tx["response_parse"].get("power_conflict")
        )),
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
