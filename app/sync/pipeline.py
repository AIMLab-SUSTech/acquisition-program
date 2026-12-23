"""Camera timebase + XPS external-latch alignment pipeline.

Pure Python/NumPy-free; suitable for offline tests and post-scan writes.
The controller external latch is *not* assumed to carry its own timestamp.
Cross-device pairing requires explicit anchor evidence; equal counts alone
never produce valid pairs.
"""
from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

SYNC_FILES = (
    "acquisition_config.json",
    "camera_frames.csv",
    "xps_external_latch.csv",
    "frame_position_map.csv",
    "motion_estimate.csv",
    "sync_quality_report.json",
    "sync_log.txt",
)


def _f(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=None):
    try:
        if v is None or v == "":
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


def _parse_bool_text(v, default=None):
    """Strict CSV boolean: True/False strings, not truthiness of 'False'."""
    if isinstance(v, bool):
        return v
    if v is None or (isinstance(v, str) and not v.strip()):
        return default
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t in {"true", "1", "yes"}:
            return True
        if t in {"false", "0", "no"}:
            return False
    raise ValueError(f"invalid boolean: {v!r}")


def normalize_frames(frames: Sequence[dict]) -> list[dict]:
    """Normalize camera timing records in receive order.

    Raw ticks are kept as Python int and also serialized as decimal strings;
    never round-trip ticks through float.
    """
    out: list[dict] = []
    prev_ticks = None
    prev_saved = None
    expected_frame_index = 0
    prev_nonpositive_tick = False
    for pos, raw in enumerate(frames):
        rec = {k: raw.get(k) for k in (
            "frame_index", "saved_index", "filename", "camera_timestamp_ticks",
            "camera_timestamp_frequency", "host_perf_counter_ns",
            "exposure_time_actual_s", "segment", "line", "direction",
            "status", "frame_time_origin", "host_monotonic_s",
        )}
        rec["frame_index"] = _i(rec.get("frame_index"), pos)
        rec["saved_index"] = _i(rec.get("saved_index"))
        rec["filename"] = rec.get("filename") or ""
        ticks = rec.get("camera_timestamp_ticks")
        if ticks is not None:
            try:
                ticks = int(str(ticks))
            except (TypeError, ValueError):
                ticks = None
        rec["camera_timestamp_ticks"] = ticks
        rec["camera_timestamp_frequency"] = _f(rec.get("camera_timestamp_frequency"))
        rec["host_perf_counter_ns"] = _i(rec.get("host_perf_counter_ns"))
        rec["exposure_time_actual_s"] = _f(rec.get("exposure_time_actual_s"))
        rec["h5_row_count"] = _i(raw.get("h5_row_count"))
        rec["h5_file_checked"] = raw.get("h5_file_checked")
        rec["h5_expected_file"] = raw.get("h5_expected_file") or ""
        rec["h5_resolved_file"] = raw.get("h5_resolved_file") or ""
        hv_raw = raw.get("h5_file_verified")
        if isinstance(hv_raw, bool):
            rec["h5_file_verified"] = hv_raw
        elif isinstance(hv_raw, str) and hv_raw.strip().lower() in {"true", "false"}:
            rec["h5_file_verified"] = hv_raw.strip().lower() == "true"
        elif hv_raw in (0, 1):
            rec["h5_file_verified"] = bool(hv_raw)
        else:
            rec["h5_file_verified"] = None
        rec["h5_validation_status"] = str(raw.get("h5_validation_status") or "")
        rec["h5_path_migrated"] = bool(
            _parse_bool_text(raw.get("h5_path_migrated"), False)
        )
        rec["source_frame_interval_s"] = _f(raw.get("frame_interval_s"))
        nominal_raw = raw.get("nominal_period_s", raw.get("nominal_frame_period_s", raw.get("frame_period_s")))
        rec["nominal_period_s"] = _f(nominal_raw)
        rec["frame_time_rel_s"] = None
        rec["frame_interval_s"] = None
        valid_raw = raw.get("valid", raw.get("frame_valid", True))
        try:
            rec["frame_valid"] = bool(_parse_bool_text(valid_raw, True))
            rec["status"] = str(rec.get("status") or "")
        except ValueError:
            rec["frame_valid"] = False
            rec["status"] = (str(rec.get("status") or "") + ";invalid_frame_valid_bool").strip(";")
        try:
            rec["dropped_frame_flag"] = bool(
                _parse_bool_text(raw.get("dropped_frame_flag"), False)
            )
        except ValueError:
            rec["dropped_frame_flag"] = True
            rec["status"] = (rec["status"] + ";invalid_dropped_bool").strip(";")
        if rec["dropped_frame_flag"]:
            rec["frame_valid"] = False
            rec["status"] = (rec["status"] + ";dropped_frame_flag").strip(";")
        rec["line"] = _i(rec.get("line"))
        rec["direction"] = _i(rec.get("direction"))
        rec["segment"] = rec.get("segment") or ""
        if rec["frame_index"] != expected_frame_index:
            # Missing first/middle frames are explicit evidence, never renumbered.
            rec["status"] = (rec["status"] + ";frame_index_gap").strip(";")
            rec["dropped_frame_flag"] = True
            rec["frame_valid"] = False
        expected_frame_index = rec["frame_index"] + 1

        hz = rec["camera_timestamp_frequency"]
        if ticks is not None and hz and hz > 0:
            if rec["frame_index"] == 0 or prev_ticks is None:
                rec["frame_time_rel_s"] = 0.0
            else:
                delta_ticks = ticks - prev_ticks
                rec["frame_interval_s"] = delta_ticks / hz
                rec["frame_time_rel_s"] = (
                    rec["frame_time_rel_s"] if False else float(ticks - _first_ticks(frames, pos))
                ) / hz
            if ticks is not None:
                if hz is None or hz <= 0:
                    rec["frame_valid"] = False
                    rec["status"] = (rec["status"] + ";missing_or_invalid_clock_frequency").strip(";")
            if prev_ticks is not None:
                dt = ticks - prev_ticks
                if dt <= 0:
                    rec["frame_valid"] = False
                    rec["dropped_frame_flag"] = True
                    rec["status"] = (rec["status"] + ";non_increasing_timestamp").strip(";")
                    prev_nonpositive_tick = True
                elif prev_nonpositive_tick:
                    # After a duplicate/regressed tick the next healthy tick
                    # necessarily spans two periods; it is not a new drop.
                    prev_nonpositive_tick = False
                else:
                    nominal = rec.get("nominal_period_s")
                    if nominal and dt / hz > 1.5 * float(nominal):
                        rec["dropped_frame_flag"] = True
                        rec["frame_valid"] = False
                        rec["status"] = (rec["status"] + ";interval_gt_1.5x").strip(";")
            prev_ticks = ticks
        else:
            if ticks is None:
                rec["frame_valid"] = False
                rec["status"] = (rec["status"] + ";missing_ticks").strip(";")
            if hz is None or hz <= 0:
                rec["frame_valid"] = False
                rec["status"] = (rec["status"] + ";missing_or_invalid_clock_frequency").strip(";")

        if rec["saved_index"] is not None:
            if prev_saved is not None and rec["saved_index"] != prev_saved + 1:
                rec["status"] = (rec["status"] + ";saved_index_gap").strip(";")
            prev_saved = rec["saved_index"]
        out.append(rec)
    return out


def _first_ticks(frames: Sequence[dict], pos: int):
    for f in frames[: pos + 1]:
        try:
            return int(str(f.get("camera_timestamp_ticks")))
        except (TypeError, ValueError):
            continue
    return 0


_H5_ROW_RE = re.compile(r"#row=(\d+)\s*$")


def mark_inferred_timestamp_gaps(frames: list[dict], nominal_frame_period_s=None) -> int:
    """Mark timestamp discontinuities even when no nominal period was recorded.

    Uses explicit nominal, per-frame camera nominal, or the minimum positive
    interval (so a single doubled interval cannot become its own reference).
    """
    expected = None
    if nominal_frame_period_s is not None:
        try:
            v = float(nominal_frame_period_s)
            if math.isfinite(v) and v > 0:
                expected = v
        except (TypeError, ValueError):
            pass
    if expected is None:
        candidates = []
        for f in frames:
            for key in ("nominal_period_s",):
                v = f.get(key)
                if isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) > 0:
                    candidates.append(float(v))
        if not candidates:
            for f in frames:
                for key in ("frame_interval_s", "source_frame_interval_s"):
                    v = f.get(key)
                    if isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) > 0:
                        candidates.append(float(v))
        if candidates:
            expected = min(candidates)
    if expected is None or expected <= 0:
        return 0
    marked = 0
    after_duplicate = False
    for f in frames[1:]:
        dt = f.get("frame_interval_s")
        if isinstance(dt, (int, float)) and dt <= 0:
            # A duplicate/regressed tick makes the following delta look large;
            # do not mislabel the next healthy frame as a dropped interval.
            after_duplicate = True
            continue
        if after_duplicate:
            after_duplicate = False
            continue
        if isinstance(dt, (int, float)) and dt > 1.5 * expected:
            if not f.get("dropped_frame_flag"):
                marked += 1
                f["status"] = (str(f.get("status") or "") + ";inferred_interval_gt_1.5x").strip(";")
            f["dropped_frame_flag"] = True
            f["frame_valid"] = False
    return marked


def annotate_frame_storage(frames: list[dict]) -> dict:
    """Separate physical frame/latch pairing from reconstruction usability.

    A frame can be physically paired yet not reconstructable if it was not
    saved, its H5 row is missing/mismatched, or two frames claim the same
    saved index / H5 target.  All raw saved_index/filename values are kept.
    """
    duplicate_saved = []
    duplicate_h5 = []
    missing_or_invalid = []
    for f in frames:
        filename = str(f.get("filename") or "").strip()
        m = _H5_ROW_RE.search(filename)
        h5_row = int(m.group(1)) if m else None
        f["h5_row"] = h5_row
        f["h5_target"] = filename
        idx = f.get("saved_index")
        reasons = []
        if idx is None:
            reasons.append("not_saved")
        elif not isinstance(idx, int) or idx < 0:
            reasons.append("invalid_saved_index")
        if filename and h5_row is not None and idx is not None and h5_row != idx:
            reasons.append("h5_row_index_mismatch")
        if idx is not None and isinstance(idx, int):
            row_count = f.get("h5_row_count")
            if isinstance(row_count, int):
                if row_count < 0:
                    reasons.append("h5_validation_failed")
                elif idx >= row_count:
                    reasons.append("h5_row_out_of_range")
        if idx is not None and not filename:
            reasons.append("missing_original_filename")
        h5_status = str(f.get("h5_validation_status") or "")
        if f.get("h5_file_verified") is False and h5_status not in {"", "not_available"}:
            reasons.append(h5_status if h5_status.startswith("h5_") else "h5_" + h5_status)
        f["storage_valid"] = not reasons
        f["storage_reason"] = ";".join(reasons)
        if reasons:
            missing_or_invalid.append(f.get("frame_index"))

    def mark_groups(key_fn, label, out_list):
        groups = {}
        for f in frames:
            key = key_fn(f)
            if key is None:
                continue
            groups.setdefault(key, []).append(f)
        for key, group in groups.items():
            if len(group) < 2:
                continue
            out_list.append(key)
            for f in group:
                f["storage_valid"] = False
                f["storage_reason"] = (f["storage_reason"] + ";" + label).strip(";")
                if f.get("frame_index") not in missing_or_invalid:
                    missing_or_invalid.append(f.get("frame_index"))

    mark_groups(
        lambda f: f.get("saved_index") if f.get("saved_index") is not None else None,
        "duplicate_saved_index", duplicate_saved,
    )
    mark_groups(
        lambda f: f.get("h5_target") or None,
        "duplicate_h5_row", duplicate_h5,
    )
    # Also catch duplicate H5 filenames that do not carry an explicit #row.
    mark_groups(
        lambda f: (f.get("filename") if (not f.get("h5_target") or "#row=" not in str(f.get("filename") or "")) and f.get("filename") else None),
        "duplicate_original_filename", duplicate_h5,
    )
    for f in frames:
        f["reconstruction_valid"] = bool(f.get("storage_valid"))
        f["reconstruction_reason"] = f.get("storage_reason") or ""
        f["export_ready"] = bool(
            f.get("storage_valid") and f.get("h5_file_verified") is True
        )
    return {
        "duplicate_saved_indices": sorted(set(duplicate_saved)),
        "duplicate_h5_rows": sorted(set(str(x) for x in duplicate_h5)),
        "missing_or_invalid_saved_frames": missing_or_invalid,
        "frames_unsaved": sum(1 for f in frames if f.get("saved_index") is None),
        "frames_reconstructable": sum(1 for f in frames if f.get("reconstruction_valid")),
        "frames_h5_verified": sum(1 for f in frames if f.get("h5_file_verified") is True),
        "frames_export_ready": sum(1 for f in frames if f.get("export_ready")),
    }


def normalize_latches(latches: Sequence[dict]) -> list[dict]:
    out = []
    for pos, raw in enumerate(latches):
        try:
            valid = bool(_parse_bool_text(raw.get("valid", True), True))
            status = str(raw.get("status") or "")
        except ValueError:
            valid = False
            status = (str(raw.get("status") or "") + ";invalid_valid_bool").strip(";")
        edge_state_raw = raw.get("edge_state")
        edge_raw = raw.get("edge")
        raw_edge_state_raw = raw.get("raw_edge_state")
        explicit_edges = []
        for v in (edge_state_raw, edge_raw, raw_edge_state_raw):
            if v is not None and str(v).strip() != "":
                explicit_edges.append(str(v).strip().lower())
        edge_fields_conflict = len(set(explicit_edges)) > 1
        canonical_raw = (
            raw_edge_state_raw if raw_edge_state_raw is not None and str(raw_edge_state_raw).strip() != ""
            else (edge_state_raw if edge_state_raw is not None and str(edge_state_raw).strip() != ""
                  else (edge_raw if edge_raw is not None and str(edge_raw).strip() != "" else "unknown"))
        )
        raw_edge = str(canonical_raw).strip().lower()
        raw_edge_norm = raw_edge if raw_edge in {"start", "end", "unknown"} else "unknown"
        rec = {
            "latch_index": _i(raw.get("latch_index"), pos),
            "raw_x": raw.get("raw_x"),
            "raw_y": raw.get("raw_y"),
            "x_unit": raw.get("x_unit") or raw.get("units") or "controller_raw",
            "y_unit": raw.get("y_unit") or raw.get("units") or "controller_raw",
            "edge_state": raw.get("edge_state") if edge_state_raw is not None else "",
            "raw_edge_state": raw_edge_state_raw if raw_edge_state_raw is not None and str(raw_edge_state_raw).strip() != "" else canonical_raw,
            "effective_edge": raw_edge_norm,
            "edge_source": "raw_latch",
            "edge_derivation_version": "",
            "effective_edge_reason": "",
            "edge_fields_conflict": edge_fields_conflict,
            "valid": valid,
            "edge": raw.get("edge") if edge_raw is not None else "",
            "status": status,
            "source": raw.get("source") or "xps_external_latch",
            "line": _i(raw.get("line")),
            "direction": _i(raw.get("direction")),
            "segment": raw.get("segment") or "",
        }
        if edge_fields_conflict:
            rec["valid"] = False
            rec["effective_edge"] = "unknown"
            rec["effective_edge_reason"] = "edge_fields_conflict"
            rec["status"] = (rec["status"] + ";edge_fields_conflict").strip(";")
        if raw_edge not in {"start", "end", "unknown"}:
            rec["valid"] = False
            rec["effective_edge"] = "unknown"
            rec["effective_edge_reason"] = "invalid_edge_enum"
            rec["status"] = (rec["status"] + ";invalid_edge_enum").strip(";")
        if rec["raw_x"] is None or rec["raw_y"] is None:
            rec["valid"] = False
            rec["status"] = (rec["status"] + ";missing_position").strip(";")
        out.append(rec)
    return out


def _explicit_true(v) -> bool:
    return _parse_bool_text(v, False) is True


def _validate_edge_derivation(derivation, cal_edge, cal_version):
    errors = []
    if not isinstance(derivation, dict):
        return ["edge_derivation_not_object"]
    derived = str(derivation.get("derived_edge") or "").strip().lower()
    if derived not in {"start", "end"}:
        errors.append("edge_derivation_derived_edge_invalid")
    for key in ("version", "calibration_version", "evidence", "device_id",
                "camera_serial", "controller_id", "input_channel",
                "applicable_scope", "fireall_polarity", "wiring_version", "wiring"):
        val = derivation.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"edge_derivation_missing_{key}")
    if not _explicit_true(derivation.get("validated")):
        errors.append("edge_derivation_validated_not_true")
    cal_version_der = derivation.get("calibration_version")
    if isinstance(cal_version_der, str) and cal_version_der.strip() and cal_version:
        if cal_version_der.strip() != str(cal_version).strip():
            errors.append("edge_derivation_calibration_version_mismatch")
    if cal_edge not in {"start", "end"}:
        errors.append("edge_derivation_requires_calibrated_edge")
    elif derived in {"start", "end"} and derived != cal_edge:
        errors.append("edge_derivation_conflicts_with_calibration_edge")
    return errors


def _binding_pick(*values):
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
    return ""


def _raw_binding_fields(acq):
    acq = acq if isinstance(acq, dict) else {}
    ident = acq.get("acquisition_identity") if isinstance(acq.get("acquisition_identity"), dict) else {}
    cam = acq.get("camera_config") if isinstance(acq.get("camera_config"), dict) else {}
    ctrl = acq.get("controller") if isinstance(acq.get("controller"), dict) else {}
    latch = acq.get("latch") if isinstance(acq.get("latch"), dict) else {}
    return {
        "camera_serial": _binding_pick(
            ident.get("camera_serial"), acq.get("camera_serial"), acq.get("camera_serial_number"),
            cam.get("serial"), cam.get("serial_number"), cam.get("camera_serial"),
        ),
        "device_id": _binding_pick(
            ident.get("device_id"), acq.get("device_id"), acq.get("device_identity"),
        ),
        "controller_id": _binding_pick(
            ident.get("controller_id"), acq.get("controller_id"), acq.get("controller_identifier"),
            acq.get("controller_device_id"), ctrl.get("device_id"), ctrl.get("identifier"),
        ),
        "input_channel": _binding_pick(
            ident.get("input_channel"), acq.get("input_channel"), acq.get("sync_input_channel"),
            acq.get("channel"), latch.get("input_channel"),
        ),
        "fireall_polarity": _binding_pick(
            ident.get("fireall_polarity"), acq.get("fireall_polarity"),
            acq.get("fire_all_polarity"), latch.get("fireall_polarity"),
        ),
        "wiring_version": _binding_pick(
            ident.get("wiring_version"), acq.get("wiring_version"), latch.get("wiring_version"),
        ),
        "wiring": _binding_pick(
            ident.get("wiring"), acq.get("wiring"), latch.get("wiring"),
        ),
        "applicable_scope": _binding_pick(
            ident.get("applicable_scope"), acq.get("applicable_scope"), acq.get("scope"),
        ),
    }


def _derivation_binding_fields(derivation):
    derivation = derivation if isinstance(derivation, dict) else {}
    return {
        "camera_serial": _binding_pick(
            derivation.get("camera_serial"), derivation.get("camera_serial_number"),
        ),
        "device_id": _binding_pick(derivation.get("device_id")),
        "controller_id": _binding_pick(derivation.get("controller_id")),
        "input_channel": _binding_pick(
            derivation.get("input_channel"), derivation.get("sync_input_channel"),
        ),
        "fireall_polarity": _binding_pick(derivation.get("fireall_polarity")),
        "wiring_version": _binding_pick(derivation.get("wiring_version")),
        "wiring": _binding_pick(derivation.get("wiring")),
        "applicable_scope": _binding_pick(derivation.get("applicable_scope")),
    }


def _validate_calibration_binding(acquisition_config, derivation):
    """Compare captured acquisition identity with derivation evidence."""
    raw_fields = _raw_binding_fields(acquisition_config)
    deriv_fields = _derivation_binding_fields(derivation)
    errors = []
    # Explicit aliases that disagree within the same record are contradictions,
    # not something to resolve by picking the first non-empty field.
    acq = acquisition_config if isinstance(acquisition_config, dict) else {}
    cam = acq.get("camera_config") if isinstance(acq.get("camera_config"), dict) else {}
    raw_serial_alias = _binding_pick(acq.get("camera_serial"), acq.get("camera_serial_number"))
    ident = acq.get("acquisition_identity") if isinstance(acq.get("acquisition_identity"), dict) else {}
    ident_serial = _binding_pick(ident.get("camera_serial"))
    cam_serial = _binding_pick(cam.get("serial"), cam.get("serial_number"), cam.get("camera_serial"))
    if raw_serial_alias and cam_serial and raw_serial_alias != cam_serial:
        errors.append("calibration_binding_raw_camera_serial_fields_conflict")
    if ident_serial and cam_serial and ident_serial != cam_serial:
        errors.append("calibration_binding_raw_identity_camera_serial_conflict")
    if ident_serial and raw_serial_alias and ident_serial != raw_serial_alias:
        errors.append("calibration_binding_raw_identity_camera_serial_conflict")
    if isinstance(cam.get("device_id"), str) and acq.get("device_id") and \
            str(cam.get("device_id")).strip() != str(acq.get("device_id")).strip():
        errors.append("calibration_binding_raw_device_id_fields_conflict")
    for key in (
        "camera_serial", "device_id", "controller_id", "input_channel",
        "fireall_polarity", "wiring_version", "wiring", "applicable_scope",
    ):
        raw_v = raw_fields.get(key, "")
        der_v = deriv_fields.get(key, "")
        if not raw_v:
            errors.append(f"calibration_binding_manual_review_missing_raw_{key}")
        if not der_v:
            errors.append(f"calibration_binding_manual_review_missing_derivation_{key}")
        if raw_v and der_v and raw_v != der_v:
            errors.append(f"calibration_binding_mismatch_{key}:raw={raw_v},derivation={der_v}")
    return errors


def apply_calibration_edges(latches: list[dict], calibration: dict | None,
                            acquisition_config: dict | None = None):
    """Resolve effective latch edge with strict raw/independent-calibration checks.

    * Raw start/end is authoritative only if independent calibration does not
      explicitly contradict it (calibration.edge or edge_derivation).
    * Raw unknown may only become start/end through an explicit, complete,
      validated edge_derivation with provenance (device/polarity/wiring/version).
    * Any conflict/contradiction/invalid enum leaves effective_edge unknown and
      returns errors; raw_edge_state is never overwritten.
    """
    cal = calibration or {}
    errors = []
    cal_edge_raw = str(cal.get("edge") or "unknown").strip().lower()
    cal_edge_invalid = cal_edge_raw not in {"start", "end", "unknown"}
    if cal_edge_invalid:
        errors.append(f"invalid_calibration_edge:{cal_edge_raw}")
        cal_edge = "unknown"
    else:
        cal_edge = cal_edge_raw
    cal_version = cal.get("version") or cal.get("calibration_version")
    derivation = cal.get("edge_derivation")
    derivation_errors = []
    if derivation is not None:
        if _strict_bool(cal.get("calibrated")) is not True:
            errors.append("edge_derivation_requires_calibrated_true")
        if _strict_bool(cal.get("edge_known")) is not True:
            errors.append("edge_derivation_requires_edge_known_true")
    derivation_derived = "unknown"
    config_errors = list(cal.get("_config_errors") or [])
    if config_errors:
        errors.extend(config_errors)
    binding_errors = []
    if derivation is not None:
        derivation_errors = _validate_edge_derivation(derivation, cal_edge, cal_version)
        if isinstance(derivation, dict):
            derivation_derived = str(derivation.get("derived_edge") or "").strip().lower()
        binding_errors = _validate_calibration_binding(acquisition_config, derivation)
        errors.extend(binding_errors)
    error_set = set(errors)
    error_set.update(derivation_errors)
    counts = {}
    force_reject = bool(config_errors or binding_errors or (derivation is not None and derivation_errors))
    for l in latches:
        raw = str(l.get("raw_edge_state") or "unknown").strip().lower()
        l["raw_edge_state"] = raw
        l["edge_source"] = ""
        l["edge_derivation_version"] = ""
        l["effective_edge"] = "unknown"
        reason = ""
        if l.get("edge_fields_conflict"):
            reason = "edge_fields_conflict"
            error_set.add(f"edge_fields_conflict:{l.get('latch_index')}")
        elif force_reject:
            reason = "calibration_binding_unverified"
        elif raw not in {"start", "end", "unknown"}:
            reason = "invalid_edge_enum"
            error_set.add(f"invalid_raw_edge_enum:{raw}")
        elif cal_edge_invalid:
            reason = "calibration_edge_invalid"
            error_set.add(f"invalid_calibration_edge:{cal_edge_raw}")
        elif raw in {"start", "end"}:
            if cal_edge in {"start", "end"} and cal_edge != raw:
                reason = "edge_conflict"
                error_set.add(f"raw_calibration_edge_conflict:raw={raw},cal={cal_edge}")
            elif derivation is not None:
                if derivation_errors:
                    reason = "edge_derivation_invalid"
                    error_set.update(derivation_errors)
                elif derivation_derived != raw:
                    reason = "edge_derivation_conflict"
                    error_set.add(
                        f"raw_derivation_edge_conflict:raw={raw},derived={derivation_derived}"
                    )
                else:
                    l["effective_edge"] = raw
                    l["edge_source"] = "raw_and_calibration_derivation"
                    l["edge_derivation_version"] = str(derivation.get("version") or "")
            else:
                l["effective_edge"] = raw
                l["edge_source"] = "raw_latch"
        else:  # raw unknown
            if derivation is None:
                reason = "edge_unknown_no_derivation"
            elif derivation_errors:
                reason = "edge_derivation_invalid"
                error_set.update(derivation_errors)
            elif cal_edge not in {"start", "end"}:
                reason = "edge_unknown_calibration_edge_missing"
                error_set.add("edge_derivation_requires_calibrated_edge")
            elif derivation_derived != cal_edge:
                reason = "edge_derivation_conflict"
                error_set.add(
                    f"calibration_derivation_edge_conflict:cal={cal_edge},derived={derivation_derived}"
                )
            else:
                l["effective_edge"] = derivation_derived
                l["edge_source"] = "derived_calibration"
                l["edge_derivation_version"] = str(derivation.get("version") or "")
        l["effective_edge_reason"] = reason
        if reason:
            counts[reason] = counts.get(reason, 0) + 1
    for reason, n in counts.items():
        error_set.add(f"{reason}:{n}")
    if derivation is not None and derivation_errors:
        for e in derivation_errors:
            error_set.add(e)
    return sorted(error_set)


def _strict_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        try:
            return int(v.strip())
        except ValueError:
            return None
    return None


def _resolve_pairing_scope(frames, latches, pairing_scope):
    """Return exact inclusive frame/latch index scope and exclusion evidence.

    Without an explicit scope the full normalized frame/latch range is used;
    anchors must sit at those true endpoints.  Excluding warm-up or dropped
    prefixes requires an explicit scope plus non-empty ``exclusion_evidence``.
    """
    errors = []
    if not frames or not latches:
        return None, ["no_valid_records"]
    f_min = min(int(r["frame_index"]) for r in frames)
    f_max = max(int(r["frame_index"]) for r in frames)
    l_min = min(int(r["latch_index"]) for r in latches)
    l_max = max(int(r["latch_index"]) for r in latches)
    if pairing_scope is None:
        scope = {
            "frame_start_index": f_min, "frame_end_index": f_max,
            "latch_start_index": l_min, "latch_end_index": l_max,
            "exclusion_evidence": "full normalized range; no records excluded",
            "explicit": False,
        }
    else:
        if not isinstance(pairing_scope, dict):
            return None, ["invalid_pairing_scope"]
        vals = {}
        for src, dst in (
            ("frame_start_index", "frame_start_index"),
            ("frame_end_index", "frame_end_index"),
            ("latch_start_index", "latch_start_index"),
            ("latch_end_index", "latch_end_index"),
        ):
            val = _strict_int(pairing_scope.get(src))
            if val is None:
                errors.append(f"pairing_scope_{src}_missing_or_invalid")
            vals[dst] = val
        evidence = pairing_scope.get("exclusion_evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            errors.append("pairing_scope_exclusion_evidence_missing")
        if errors:
            return None, errors
        if (vals["frame_start_index"] < f_min or vals["frame_end_index"] > f_max
                or vals["frame_start_index"] > vals["frame_end_index"]):
            errors.append("pairing_scope_frame_range_invalid")
        if (vals["latch_start_index"] < l_min or vals["latch_end_index"] > l_max
                or vals["latch_start_index"] > vals["latch_end_index"]):
            errors.append("pairing_scope_latch_range_invalid")
        if errors:
            return None, errors
        scope = dict(vals)
        scope["exclusion_evidence"] = evidence.strip()
        scope["explicit"] = True
    f_by = {int(r["frame_index"]): r for r in frames}
    l_by = {int(r["latch_index"]): r for r in latches}
    fs, fe = scope["frame_start_index"], scope["frame_end_index"]
    ls, le = scope["latch_start_index"], scope["latch_end_index"]
    if fs not in f_by or fe not in f_by:
        errors.append("scope_frame_endpoint_missing")
    elif not f_by[fs].get("frame_valid") or not f_by[fe].get("frame_valid"):
        errors.append("scope_frame_endpoint_invalid")
    if ls not in l_by or le not in l_by:
        errors.append("scope_latch_endpoint_missing")
    elif not l_by[ls].get("valid") or not l_by[le].get("valid"):
        errors.append("scope_latch_endpoint_invalid")
    if (fe - fs) != (le - ls):
        errors.append("scope_endpoint_span_mismatch")
    if errors:
        return None, errors
    return scope, []


def validate_anchors(
    frames: list[dict], latches: list[dict], anchors: Sequence[dict] | None,
    pairing_scope: dict | None = None,
):
    """Strictly validate explicit start/end pairing evidence.

    Requirements: unique frame/latch indices; all anchors exist and are valid;
    non-empty evidence; exactly one start at true scope start and one end at
    true scope end; optional internal anchors; consistent offset.  Count
    equality, labels alone, missing/fake endpoints or duplicate anchors never
    establish a mapping.
    """
    errors: list[str] = []
    scope, scope_errors = _resolve_pairing_scope(frames, latches, pairing_scope)
    if scope_errors:
        errors.extend(scope_errors)
        return None, errors, [], scope
    if not anchors:
        return None, ["no_pairing_anchor_evidence"], [], scope
    f_indices = [int(r["frame_index"]) for r in frames]
    l_indices = [int(r["latch_index"]) for r in latches]
    if any(b <= a for a, b in zip(f_indices, f_indices[1:])):
        errors.append("frame_index_order_or_uniqueness_invalid")
    if any(b <= a for a, b in zip(l_indices, l_indices[1:])):
        errors.append("latch_index_order_or_uniqueness_invalid")
    if errors:
        return None, errors, [], scope
    f_by = {int(r["frame_index"]): r for r in frames}
    l_by = {int(r["latch_index"]): r for r in latches}
    parsed = []
    seen_f, seen_l = set(), set()
    for raw in anchors:
        if not isinstance(raw, dict):
            errors.append("invalid_anchor_record")
            continue
        fi = _strict_int(raw.get("frame_index"))
        li = _strict_int(raw.get("latch_index"))
        kind = str(raw.get("kind") or "").strip().lower()
        evidence = raw.get("evidence")
        if fi is None or li is None:
            errors.append("anchor_missing_or_invalid_index")
            continue
        if kind not in {"start", "end", "anchor"}:
            errors.append(f"anchor_invalid_kind:{kind or 'empty'}")
        if not isinstance(evidence, str) or not evidence.strip():
            errors.append(f"anchor_missing_evidence:{fi}:{li}")
            evidence = ""
        if fi in seen_f:
            errors.append(f"duplicate_anchor_frame:{fi}")
        if li in seen_l:
            errors.append(f"duplicate_anchor_latch:{li}")
        seen_f.add(fi)
        seen_l.add(li)
        f = f_by.get(fi)
        l = l_by.get(li)
        if f is None:
            errors.append(f"anchor_frame_missing:{fi}")
        elif not f.get("frame_valid"):
            errors.append(f"anchor_frame_invalid:{fi}")
        if l is None:
            errors.append(f"anchor_latch_missing:{li}")
        elif not l.get("valid"):
            errors.append(f"anchor_latch_invalid:{li}")
        rec = {
            "frame_index": fi, "latch_index": li, "kind": kind,
            "evidence": evidence.strip(),
        }
        if raw.get("line") is not None:
            rec["line"] = raw.get("line")
            if f is not None and f.get("line") is not None and str(f.get("line")) != str(raw.get("line")):
                errors.append(f"anchor_line_mismatch:{fi}:{li}")
        if raw.get("segment") is not None:
            rec["segment"] = raw.get("segment")
            if f is not None and f.get("segment") is not None and str(f.get("segment")) != str(raw.get("segment")):
                errors.append(f"anchor_segment_mismatch:{fi}:{li}")
        parsed.append(rec)
    if len(parsed) < 2:
        errors.append("need_start_and_end_anchors")
    starts = [p for p in parsed if p["kind"] == "start"]
    ends = [p for p in parsed if p["kind"] == "end"]
    if len(starts) != 1:
        errors.append("need_exactly_one_start_anchor")
    if len(ends) != 1:
        errors.append("need_exactly_one_end_anchor")
    if starts and (starts[0]["frame_index"] != scope["frame_start_index"]
                   or starts[0]["latch_index"] != scope["latch_start_index"]):
        errors.append("start_anchor_not_at_scope_start")
    if ends and (ends[0]["frame_index"] != scope["frame_end_index"]
                 or ends[0]["latch_index"] != scope["latch_end_index"]):
        errors.append("end_anchor_not_at_scope_end")
    if parsed:
        deltas = {p["latch_index"] - p["frame_index"] for p in parsed}
        if len(deltas) != 1:
            errors.append("inconsistent_anchor_offset")
        ordered_f = sorted(parsed, key=lambda p: p["frame_index"])
        if [p["frame_index"] for p in ordered_f] != sorted(p["frame_index"] for p in ordered_f):
            errors.append("anchor_order_invalid")
        # anchors must lie within the declared scope
        for p in parsed:
            if not (scope["frame_start_index"] <= p["frame_index"] <= scope["frame_end_index"]):
                errors.append(f"anchor_frame_outside_scope:{p['frame_index']}")
            if not (scope["latch_start_index"] <= p["latch_index"] <= scope["latch_end_index"]):
                errors.append(f"anchor_latch_outside_scope:{p['latch_index']}")
        if len(ordered_f) >= 2:
            for a, b in zip(ordered_f, ordered_f[1:]):
                if a["latch_index"] >= b["latch_index"]:
                    errors.append("anchor_latch_order_not_increasing")
    if errors:
        return None, errors, parsed, scope
    delta = parsed[0]["latch_index"] - parsed[0]["frame_index"]
    return delta, [], parsed, scope


def _duplicate_indices(records, key):
    seen, dup = set(), set()
    for r in records:
        v = r.get(key)
        if v in seen:
            dup.add(v)
        seen.add(v)
    return dup


def build_frame_latch_map(
    frames: list[dict], latches: list[dict], anchors=None,
    pairing_scope: dict | None = None,
):
    delta, errors, used_anchors, scope = validate_anchors(
        frames, latches, anchors, pairing_scope
    )
    l_by_idx = {r["latch_index"]: r for r in latches}
    f_by_idx = {r["frame_index"]: r for r in frames}
    dup_f = _duplicate_indices(frames, "frame_index")
    dup_l = _duplicate_indices(latches, "latch_index")
    anchor_by_f = {p["frame_index"]: p for p in used_anchors}
    rows = []
    trusted = False
    prev_frame_index = None
    prev_l_idx = None
    prev_line = None
    prev_segment = ""
    has_prev_scope = False
    pending_line_change = False
    pending_segment_change = False
    segment_unverified_rows = 0
    segment_changes = 0
    scope_frames = []
    if scope is not None:
        scope_frames = [
            f for f in frames
            if scope["frame_start_index"] <= f.get("frame_index", -1) <= scope["frame_end_index"]
        ]
    has_line_metadata = any(f.get("line") is not None for f in scope_frames)
    has_segment_metadata = any(str(f.get("segment") or "").strip() for f in scope_frames)
    extra_latch_indices = set()
    if delta is not None and scope is not None:
        expected_l = {
            f["frame_index"] + delta for f in frames
            if scope["frame_start_index"] <= f["frame_index"] <= scope["frame_end_index"]
        }
        for l in latches:
            if (scope["latch_start_index"] <= l["latch_index"] <= scope["latch_end_index"]
                    and l["latch_index"] not in expected_l):
                extra_latch_indices.add(l["latch_index"])
    for f in frames:
        row = {
            "frame_index": f["frame_index"],
            "saved_index": f.get("saved_index"),
            "filename": f.get("filename"),
            "latch_index": None,
            "pairing_basis": "none",
            "match_valid": False,
            "raw_edge_state": "",
            "effective_edge": "",
            "edge_source": "",
            "line": f.get("line"),
            "direction": f.get("direction"),
            "segment": f.get("segment"),
            "validity": "unpaired",
            "reason": "",
        }
        fi = f["frame_index"]
        if delta is None:
            row["reason"] = ";".join(errors) or "no_pairing_evidence"
            rows.append(row)
            continue
        in_scope = scope["frame_start_index"] <= fi <= scope["frame_end_index"]
        if not in_scope:
            row["reason"] = "outside_pairing_scope"
            rows.append(row)
            continue
        l_idx = fi + delta
        l = l_by_idx.get(l_idx)
        if l is not None:
            row["raw_edge_state"] = l.get("raw_edge_state") or l.get("edge_state") or ""
            row["effective_edge"] = l.get("effective_edge") or ""
            row["edge_source"] = l.get("edge_source") or ""
        anchor = anchor_by_f.get(fi)
        cur_line = f.get("line")
        cur_segment = str(f.get("segment") or "")
        if has_prev_scope:
            if has_line_metadata and cur_line != prev_line:
                trusted = False
                pending_line_change = True
                segment_changes += 1
            if has_segment_metadata and cur_segment != prev_segment:
                trusted = False
                pending_segment_change = True
                segment_changes += 1
        # A gap in frame numbering, an extra latch, or an extra/unmatched
        # latch breaks trust until the next explicit anchor.
        if prev_frame_index is not None and fi != prev_frame_index + 1:
            trusted = False
        if prev_l_idx is not None and l_idx > prev_l_idx + 1:
            trusted = False
        if any(l_idx - 1 < e < l_idx for e in extra_latch_indices) or (l is None and fi in anchor_by_f):
            if fi not in anchor_by_f:
                trusted = False
        if fi in dup_f:
            row["latch_index"] = l_idx
            row["reason"] = "duplicate_frame_index"
            trusted = False
            rows.append(row)
            prev_frame_index = fi
            prev_l_idx = l_idx
            prev_line = cur_line
            prev_segment = cur_segment
            has_prev_scope = True
            continue
        is_anchor = anchor is not None
        segment_evidence_ok = True
        if is_anchor and (pending_line_change or pending_segment_change):
            if pending_line_change:
                a_line = anchor.get("line")
                if a_line is None or cur_line is None or str(a_line) != str(cur_line):
                    segment_evidence_ok = False
            if pending_segment_change:
                a_seg = anchor.get("segment")
                if a_seg is None or not cur_segment or str(a_seg) != cur_segment:
                    segment_evidence_ok = False
        row_ok = True
        reason = ""
        if l is None:
            row_ok = False
            reason = "missing_latch"
        elif l["latch_index"] in dup_l:
            row_ok = False
            reason = "duplicate_latch_index"
        elif not f.get("frame_valid"):
            row_ok = False
            reason = "camera_frame_invalid"
        elif not l.get("valid"):
            row_ok = False
            reason = "latch_invalid"
        elif str(l.get("effective_edge") or l.get("edge_state") or "unknown").lower() not in {"start", "end"}:
            row_ok = False
            reason = l.get("effective_edge_reason") or "edge_unknown"
        elif not trusted and not is_anchor:
            row_ok = False
            if pending_line_change or pending_segment_change:
                row["reason"] = "untrusted_after_segment_change"
                segment_unverified_rows += 1
            else:
                row["reason"] = "untrusted_after_previous_anomaly"
            reason = row["reason"]
        if is_anchor:
            # An anchor after a line/segment change must carry the matching
            # segment evidence; a generic start/end label cannot restore a
            # fresh segment's offset.
            if not segment_evidence_ok:
                row_ok = False
                reason = "anchor_missing_segment_evidence"
                trusted = False
                row["reason"] = reason
                segment_unverified_rows += 1
            else:
                # Anchor already passed existence/validity/evidence checks.
                if not row_ok and reason == "untrusted_after_previous_anomaly":
                    row_ok = True
                    reason = ""
                if row_ok:
                    trusted = True
                    pending_line_change = False
                    pending_segment_change = False
                    row["pairing_basis"] = "anchor_evidence"
                else:
                    # An explicitly anchored row may be identity-known but cannot
                    # be valid if edge/position conditions above failed.
                    trusted = True if reason == "edge_unknown" else False
        if is_anchor and not segment_evidence_ok:
            row_ok = False
            row["reason"] = "anchor_missing_segment_evidence"
        if row_ok:
            row["latch_index"] = l_idx
            row["match_valid"] = True
            row["validity"] = "paired"
            if is_anchor:
                row["pairing_basis"] = "anchor_evidence"
            else:
                row["pairing_basis"] = "anchored_offset_with_edge"
            row["reason"] = ""
        else:
            row["latch_index"] = l_idx if l is not None else None
            row["reason"] = reason or "unpaired"
            if not is_anchor:
                if reason not in {"untrusted_after_previous_anomaly"}:
                    trusted = False
            row["pairing_basis"] = "anchored_offset" if l is not None else "none"
        rows.append(row)
        prev_frame_index = fi
        prev_l_idx = l_idx
        prev_line = cur_line
        prev_segment = cur_segment
        has_prev_scope = True
    return rows, {
        "delta": delta,
        "errors": errors,
        "anchors": used_anchors,
        "scope": scope,
        "extra_latch_indices": sorted(extra_latch_indices),
        "duplicate_frame_indices": sorted(dup_f),
        "duplicate_latch_indices": sorted(dup_l),
        "segment_changes": segment_changes,
        "segment_unverified_rows": segment_unverified_rows,
    }


def _finite_number(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _strict_bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        t = v.strip().lower()
        if t == "true":
            return True
        if t == "false":
            return False
    return None


def estimate_motion_rows(
    frames: list[dict],
    latches: list[dict],
    mapping_rows: list[dict],
    *,
    calibration: dict | None = None,
    velocity_by_frame: dict[int, dict] | None = None,
    trajectory_segments: Sequence[dict] | None = None,
):
    """Per-frame motion estimates; explicit calibration is mandatory.

    Convention: X/Y are physical axes in mm/mm/s.  ``latency_s`` is
    ``latch_time - target_exposure_edge_time``.  Let T be actual exposure
    time and v the constant velocity.  With p = latch position:

      start edge latch: t0 = -latency, start = p + v*t0, center = p+v*(t0+T/2), end = p+v*(t0+T)
      end edge latch:   t0 = -T-latency, start = p + v*t0, center = p+v*(t0+T/2), end = p+v*(t0+T)

    So end - start = v*T for both edges and zero/nonzero latency.

    Required calibration keys: calibrated=true, edge_known=true,
    units_confirmed=true, edge in {start,end}, latency_s (or
    start_latency_s/end_latency_s for selected edge), x_scale_to_mm,
    y_scale_to_mm, x_direction, y_direction, x_offset_mm, y_offset_mm.
    Missing, non-finite or invalid values make the row invalid; explicit
    zero latency/offset is accepted.  Velocity requires both vx and vy finite.
    """
    cal = calibration or {}
    edge = str(cal.get("edge") or "unknown").strip().lower()
    l_by = {r["latch_index"]: r for r in latches}
    f_by = {r["frame_index"]: r for r in frames}
    vel = velocity_by_frame or {}
    out = []
    for m in mapping_rows:
        rec = {
            "frame_index": m["frame_index"], "saved_index": m.get("saved_index"),
            "filename": m.get("filename"), "latch_index": m.get("latch_index"),
            "start_x_mm": "", "start_y_mm": "", "center_x_mm": "", "center_y_mm": "",
            "end_x_mm": "", "end_y_mm": "", "vx_mm_s": "", "vy_mm_s": "",
            "ax_mm_s2": "", "ay_mm_s2": "", "displacement_x_mm": "",
            "displacement_y_mm": "", "calibration_latency_s": "",
            "edge": edge, "method": "unavailable", "motion_valid": False,
            "reason": "",
        }
        if not m.get("match_valid"):
            rec["reason"] = m.get("reason") or "unpaired"
            out.append(rec)
            continue
        f = f_by.get(m["frame_index"]) or {}
        l = l_by.get(m["latch_index"]) or {}
        pos_x = _finite_number(l.get("raw_x"))
        pos_y = _finite_number(l.get("raw_y"))
        if pos_x is None or pos_y is None:
            rec["reason"] = "missing_or_nonfinite_latch_position"
            out.append(rec)
            continue
        problems = []
        effective_latch_edge = str(l.get("effective_edge") or "").strip().lower()
        if effective_latch_edge not in {"start", "end"}:
            problems.append("latch_effective_edge_unknown")
        elif effective_latch_edge != edge:
            problems.append("latch_effective_edge_mismatch_calibration")
        if _strict_bool(cal.get("calibrated")) is not True:
            problems.append("calibrated_not_true")
        if _strict_bool(cal.get("edge_known")) is not True:
            problems.append("edge_known_not_true")
        if _strict_bool(cal.get("units_confirmed")) is not True:
            problems.append("units_confirmed_not_true")
        if edge not in {"start", "end"}:
            problems.append("edge_not_start_or_end")
        # Latency: selected-edge override, else common latency. Must be explicit.
        raw_latency = None
        edge_key = "start_latency_s" if edge == "start" else "end_latency_s"
        if cal.get(edge_key) is not None:
            raw_latency = cal.get(edge_key)
        elif cal.get("latency_s") is not None:
            raw_latency = cal.get("latency_s")
        else:
            problems.append(f"missing_latency_s:{edge_key}/latency_s")
        latency = _finite_number(raw_latency) if raw_latency is not None else None
        if raw_latency is not None and (latency is None or latency < 0):
            problems.append("invalid_latency_s")
            latency = None
        # Unit scale, direction, zero offset are all mandatory. Values may be
        # explicitly 1/-1/0 but may not be silently defaulted.
        for key in ("x_scale_to_mm", "y_scale_to_mm"):
            if key not in cal or cal.get(key) is None:
                problems.append(f"missing_{key}")
        xs = _finite_number(cal.get("x_scale_to_mm"))
        ys = _finite_number(cal.get("y_scale_to_mm"))
        if xs is not None and xs <= 0:
            problems.append("invalid_x_scale_to_mm")
        if ys is not None and ys <= 0:
            problems.append("invalid_y_scale_to_mm")
        for key in ("x_direction", "y_direction"):
            val = _finite_number(cal.get(key))
            if val is None or val not in (-1.0, 1.0):
                problems.append(f"missing_or_invalid_{key}")
        for key in ("x_offset_mm", "y_offset_mm"):
            if key not in cal or cal.get(key) is None:
                problems.append(f"missing_{key}")
        xo = _finite_number(cal.get("x_offset_mm"))
        yo = _finite_number(cal.get("y_offset_mm"))
        if "x_offset_mm" in cal and cal.get("x_offset_mm") is not None and xo is None:
            problems.append("invalid_x_offset_mm")
        if "y_offset_mm" in cal and cal.get("y_offset_mm") is not None and yo is None:
            problems.append("invalid_y_offset_mm")
        x_dir = _finite_number(cal.get("x_direction"))
        y_dir = _finite_number(cal.get("y_direction"))
        # Exposure
        exp = _finite_number(f.get("exposure_time_actual_s"))
        if exp is None or exp <= 0:
            problems.append("missing_or_invalid_actual_exposure")
        # Velocity components must both be explicitly present and finite.
        v = vel.get(m["frame_index"])
        vx = vy = None
        if not isinstance(v, dict):
            problems.append("no_velocity_reference")
        else:
            if _strict_bool(v.get("uniform")) is not True:
                problems.append("nonuniform_pvt_requires_feedback_or_local_fit")
            if "vx" not in v or "vy" not in v:
                problems.append("missing_velocity_component")
            vx = _finite_number(v.get("vx"))
            vy = _finite_number(v.get("vy"))
            if ("vx" in v and vx is None) or ("vy" in v and vy is None):
                problems.append("nonfinite_velocity_component")
        if problems:
            rec["reason"] = ";".join(dict.fromkeys(problems))
            out.append(rec)
            continue
        px = pos_x * xs * x_dir + xo
        py = pos_y * ys * y_dir + yo
        if edge == "start":
            t0 = -latency
        else:
            t0 = -exp - latency
        sx = px + vx * t0
        sy = py + vy * t0
        cx = px + vx * (t0 + exp / 2.0)
        cy = py + vy * (t0 + exp / 2.0)
        ex = px + vx * (t0 + exp)
        ey = py + vy * (t0 + exp)
        ax = _finite_number(v.get("ax"))
        ay = _finite_number(v.get("ay"))
        rec.update({
            "start_x_mm": sx, "start_y_mm": sy,
            "center_x_mm": cx, "center_y_mm": cy,
            "end_x_mm": ex, "end_y_mm": ey,
            "vx_mm_s": vx, "vy_mm_s": vy,
            "ax_mm_s2": ax if ax is not None else "",
            "ay_mm_s2": ay if ay is not None else "",
            "displacement_x_mm": vx * exp, "displacement_y_mm": vy * exp,
            "calibration_latency_s": latency, "method": "constant_velocity_edge_time",
            "motion_valid": True, "reason": "",
        })
        out.append(rec)
    return out


def _write_csv(path: Path, rows: Sequence[dict], fields: Sequence[str]):
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(fields), extrasaction="ignore")
        w.writeheader()
        for r in rows:
            rr = dict(r)
            for k, v in list(rr.items()):
                if k == "camera_timestamp_ticks" and v is not None:
                    rr[k] = str(v)
            w.writerow(rr)


def write_sync_outputs(
    out_dir: str | Path,
    *,
    mode: str,
    config: dict,
    frames: Sequence[dict],
    latches: Sequence[dict] | None = None,
    anchors: Sequence[dict] | None = None,
    pairing_scope: dict | None = None,
    calibration: dict | None = None,
    velocity_by_frame: dict[int, dict] | None = None,
    log_events: Sequence[dict] | None = None,
    nominal_frame_period_s: float | None = None,
    errors: Sequence[str] | None = None,
    conclusion: str | None = None,
) -> dict:
    """Write complete sync/ directory; returns quality report.

    mode: legacy | camera_timestamp | camera_timestamp_xps_latch
    Legacy writes nothing. All write errors propagate after logging.
    """
    if mode == "legacy":
        return {"mode": mode, "files": []}
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if mode not in {"camera_timestamp", "camera_timestamp_xps_latch"}:
        raise ValueError(f"unsupported sync mode: {mode}")
    frames_in = []
    for raw in frames:
        r = dict(raw)
        if nominal_frame_period_s is not None:
            r["nominal_frame_period_s"] = nominal_frame_period_s
        frames_in.append(r)
    fr = normalize_frames(frames_in)
    mark_inferred_timestamp_gaps(fr, nominal_frame_period_s)
    storage_info = annotate_frame_storage(fr)
    la = normalize_latches(latches or []) if mode == "camera_timestamp_xps_latch" else []
    edge_errors = []
    if la:
        edge_errors = apply_calibration_edges(la, calibration, config)
    if mode == "camera_timestamp":
        mapping = [{
            "frame_index": f["frame_index"], "saved_index": f.get("saved_index"),
            "filename": f.get("filename"), "latch_index": None,
            "pairing_basis": "camera_only", "match_valid": False,
            "line": f.get("line"), "direction": f.get("direction"),
            "segment": f.get("segment"), "validity": "not_applicable",
            "reason": "no_latch_in_camera_only_mode",
        } for f in fr]
        anchor_info = {"delta": None, "errors": [], "anchors": [], "scope": None}
    else:
        mapping, anchor_info = build_frame_latch_map(
            fr, la, anchors, pairing_scope
        )
    estimates = estimate_motion_rows(
        fr, la, mapping, calibration=calibration,
        velocity_by_frame=velocity_by_frame,
    ) if mode == "camera_timestamp_xps_latch" else []

    f_by_frame = {f["frame_index"]: f for f in fr}
    for m in mapping:
        f = f_by_frame.get(m["frame_index"])
        storage_ok = bool(f and f.get("reconstruction_valid"))
        m["reconstruction_valid"] = bool(storage_ok and m.get("match_valid"))
        if m["reconstruction_valid"]:
            m["reconstruction_reason"] = ""
        elif f and f.get("reconstruction_reason"):
            m["reconstruction_reason"] = f["reconstruction_reason"]
        elif not m.get("match_valid"):
            m["reconstruction_reason"] = "not_paired"
        else:
            m["reconstruction_reason"] = "camera_frame_invalid"
        m["h5_file_verified"] = f.get("h5_file_verified") if f else None
        m["export_ready"] = bool(
            m["reconstruction_valid"] and f and f.get("h5_file_verified") is True
        )
    m_by_frame = {m["frame_index"]: m for m in mapping}
    for e in estimates:
        m = m_by_frame.get(e.get("frame_index"))
        e["reconstruction_valid"] = bool(m and m.get("reconstruction_valid"))
        e["reconstruction_reason"] = m.get("reconstruction_reason", "") if m else ""
        e["h5_file_verified"] = m.get("h5_file_verified") if m else None
        e["image_export_ready"] = bool(m and m.get("export_ready"))
        e["motion_export_ready"] = bool(
            e["image_export_ready"] and e.get("motion_valid")
        )
        # For motion_estimate.csv export_ready is the motion-compensation gate.
        # Image/file export remains frame_position_map.export_ready and
        # image_export_ready on this row.
        e["export_ready"] = e["motion_export_ready"]

    tick_all = [f for f in fr if f.get("camera_timestamp_ticks") is not None]
    gap_count = sum(1 for f in fr if f.get("dropped_frame_flag"))
    dup_count = 0
    noninc_count = 0
    prev = None
    for f in tick_all:
        t = f["camera_timestamp_ticks"]
        if prev is not None:
            if t == prev:
                dup_count += 1
            if t <= prev:
                noninc_count += 1
        prev = t
    tick_valid = [f for f in fr if f.get("frame_valid") and f.get("camera_timestamp_ticks") is not None]
    latch_valid = [l for l in la if l.get("valid")]
    paired = [m for m in mapping if m.get("match_valid")]
    motion_valid = [m for m in estimates if m.get("motion_valid")]
    errs = list(errors or []) + list(anchor_info.get("errors") or []) + list(edge_errors)
    if gap_count:
        errs.append(f"camera_gap_flags:{gap_count}")
    if dup_count:
        errs.append(f"camera_duplicate_ticks:{dup_count}")
    if noninc_count:
        errs.append(f"camera_timestamp_non_increasing:{noninc_count}")
    if storage_info.get("duplicate_saved_indices"):
        errs.append("camera_duplicate_saved_indices:" + ",".join(
            str(x) for x in storage_info["duplicate_saved_indices"]
        ))
    if storage_info.get("duplicate_h5_rows"):
        errs.append("camera_duplicate_h5_rows:" + ",".join(
            str(x) for x in storage_info["duplicate_h5_rows"]
        ))
    for f in fr:
        if f.get("saved_index") is not None and not f.get("storage_valid"):
            errs.append(f"camera_saved_target_invalid:{f['frame_index']}:{f.get('storage_reason', '')}")
    if anchor_info.get("segment_changes") and anchor_info.get("segment_unverified_rows"):
        errs.append(
            f"segment_change_unverified:{anchor_info['segment_unverified_rows']}"
        )
    segment_fields = {
        "segment_changes": anchor_info.get("segment_changes", 0),
        "segment_unverified_rows": anchor_info.get("segment_unverified_rows", 0),
    }
    if mode == "camera_timestamp_xps_latch":
        if len(fr) != len(la):
            errs.append("frame_latch_count_mismatch")
        if anchor_info.get("delta") is None and not anchor_info.get("errors"):
            errs.append("no_pairing_anchor_evidence")
        for idx in anchor_info.get("extra_latch_indices") or []:
            errs.append(f"extra_latch_index:{idx}")
        for idx in anchor_info.get("duplicate_frame_indices") or []:
            errs.append(f"duplicate_frame_index:{idx}")
        for idx in anchor_info.get("duplicate_latch_indices") or []:
            errs.append(f"duplicate_latch_index:{idx}")
        n_edge_unknown = sum(1 for m in mapping if m.get("reason") == "edge_unknown")
        if n_edge_unknown:
            errs.append(f"edge_unknown:{n_edge_unknown}")
        # coverage diagnostics within the declared scope only; out-of-scope
        # records are retained in raw CSV but explicitly excluded, not errors.
        scope_info = anchor_info.get("scope") or {}
        frame_lat = {m["latch_index"] for m in mapping if m.get("latch_index") is not None}
        for l in la:
            idx = l["latch_index"]
            if scope_info and not (
                scope_info.get("latch_start_index", idx) <= idx <= scope_info.get("latch_end_index", idx)
            ):
                continue
            if idx not in frame_lat:
                errs.append(f"latch_without_frame:{idx}")
    report = {
        "schema": "xps_camera_sync_quality_v1",
        "mode": mode,
        "camera_frames_total": len(fr),
        "camera_frames_valid": len(tick_valid),
        "camera_frames_saved": sum(1 for f in fr if f.get("saved_index") is not None),
        "camera_frames_unsaved": sum(1 for f in fr if f.get("saved_index") is None),
        "camera_frames_reconstructable": storage_info.get("frames_reconstructable", 0),
        "camera_frames_h5_verified": storage_info.get("frames_h5_verified", 0),
        "camera_frames_export_ready": (
            sum(1 for m in mapping if m.get("export_ready"))
            if mode == "camera_timestamp_xps_latch"
            else storage_info.get("frames_export_ready", 0)
        ),
        "camera_frames_storage_invalid": sum(
            1 for f in fr if f.get("saved_index") is not None and not f.get("storage_valid")
        ),
        "camera_gap_flags": gap_count,
        "camera_duplicate_ticks": dup_count,
        "camera_duplicate_saved_indices": storage_info.get("duplicate_saved_indices", []),
        "camera_duplicate_h5_rows": storage_info.get("duplicate_h5_rows", []),
        "segment_changes": segment_fields["segment_changes"],
        "segment_unverified_rows": segment_fields["segment_unverified_rows"],
        "latch_records": len(la),
        "latch_valid": len(latch_valid),
        "paired_frames": len(paired),
        "unpaired_frames": len(mapping) - len(paired),
        "motion_estimates_valid": len(motion_valid),
        "motion_estimates_image_export_ready": sum(
            1 for e in estimates if e.get("image_export_ready")
        ),
        "motion_estimates_motion_export_ready": sum(
            1 for e in estimates if e.get("motion_export_ready")
        ),
        "frame_latch_count_match": len(fr) == len(la) if mode == "camera_timestamp_xps_latch" else None,
        "pairing_delta": anchor_info.get("delta"),
        "pairing_scope": anchor_info.get("scope"),
        "anchor_count": len(anchor_info.get("anchors") or []),
        "anchors": anchor_info.get("anchors") or [],
        "extra_latch_indices": anchor_info.get("extra_latch_indices") or [],
        "duplicate_frame_indices": anchor_info.get("duplicate_frame_indices") or [],
        "duplicate_latch_indices": anchor_info.get("duplicate_latch_indices") or [],
        "errors": errs,
        "conclusion": conclusion or (
            "paired_with_anchor_evidence" if paired and not errs else
            "diagnostic_only_pairing_not_confirmed"
        ),
        "hardware_verified": False,
        "notes": [
            "Timestamp clock and host monotonic clock are independent.",
            "External latch position has no controller timestamp; pairing requires evidence.",
            "Equal frame/latch counts alone are not evidence.",
            "Absolute time semantics of camera timestamp and latch edge must be field-calibrated.",
        ],
    }
    # Write all files with explicit failures propagating to caller.
    (out / "acquisition_config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    frame_fields = [
        "frame_index", "saved_index", "filename", "camera_timestamp_ticks",
        "camera_timestamp_frequency", "frame_time_rel_s", "frame_interval_s",
        "host_perf_counter_ns", "exposure_time_actual_s", "frame_valid",
        "dropped_frame_flag", "status", "segment", "line", "direction",
        "nominal_period_s", "source_frame_interval_s", "h5_row",
        "h5_expected_file", "h5_resolved_file", "h5_file_verified",
        "h5_validation_status", "h5_path_migrated", "h5_row_count",
        "storage_valid", "storage_reason", "reconstruction_valid",
        "reconstruction_reason", "export_ready",
    ]
    _write_csv(out / "camera_frames.csv", fr, frame_fields)
    latch_fields = [
        "latch_index", "raw_x", "raw_y", "x_unit", "y_unit",
        "edge_state", "raw_edge_state", "effective_edge", "edge_source",
        "edge_derivation_version", "effective_edge_reason",
        "edge", "valid", "status", "source", "line", "direction", "segment",
    ]
    _write_csv(out / "xps_external_latch.csv", la, latch_fields)
    map_fields = [
        "frame_index", "saved_index", "filename", "latch_index",
        "pairing_basis", "match_valid", "raw_edge_state", "effective_edge",
        "edge_source", "line", "direction", "segment",
        "reconstruction_valid", "reconstruction_reason",
        "h5_file_verified", "export_ready",
        "validity", "reason",
    ]
    _write_csv(out / "frame_position_map.csv", mapping, map_fields)
    est_fields = [
        "frame_index", "saved_index", "filename", "latch_index",
        "start_x_mm", "start_y_mm", "center_x_mm", "center_y_mm",
        "end_x_mm", "end_y_mm", "vx_mm_s", "vy_mm_s", "ax_mm_s2", "ay_mm_s2",
        "displacement_x_mm", "displacement_y_mm", "calibration_latency_s",
        "edge", "method", "motion_valid",
        "reconstruction_valid", "reconstruction_reason",
        "h5_file_verified", "image_export_ready", "motion_export_ready",
        "export_ready", "reason",
    ]
    _write_csv(out / "motion_estimate.csv", estimates, est_fields)
    (out / "sync_quality_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log_lines = [f"mode={mode}", f"frames={len(fr)} latches={len(la)} paired={len(paired)}"]
    for ev in log_events or []:
        log_lines.append(json.dumps(ev, ensure_ascii=False))
    for e in errs:
        log_lines.append(f"ERROR {e}")
    (out / "sync_log.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return report
