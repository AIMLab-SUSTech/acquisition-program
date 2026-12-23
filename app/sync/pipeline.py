"""Camera timebase + XPS external-latch alignment pipeline.

Pure Python/NumPy-free; suitable for offline tests and post-scan writes.
The controller external latch is *not* assumed to carry its own timestamp.
Cross-device pairing requires explicit anchor evidence; equal counts alone
never produce valid pairs.
"""
from __future__ import annotations

import csv
import json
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


def normalize_frames(frames: Sequence[dict]) -> list[dict]:
    """Normalize camera timing records in receive order.

    Raw ticks are kept as Python int and also serialized as decimal strings;
    never round-trip ticks through float.
    """
    out: list[dict] = []
    prev_ticks = None
    prev_saved = None
    expected_frame_index = 0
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
        rec["frame_time_rel_s"] = None
        rec["frame_interval_s"] = None
        valid = raw.get("valid", raw.get("frame_valid", True))
        rec["frame_valid"] = bool(valid)
        rec["dropped_frame_flag"] = False
        rec["status"] = str(rec.get("status") or "")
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
            if prev_ticks is not None:
                dt = ticks - prev_ticks
                if dt <= 0:
                    rec["frame_valid"] = False
                    rec["dropped_frame_flag"] = True
                    rec["status"] = (rec["status"] + ";non_increasing_timestamp").strip(";")
                else:
                    nominal = rec.get("nominal_frame_period_s")
                    if raw.get("nominal_frame_period_s"):
                        nominal = _f(raw.get("nominal_frame_period_s"))
                    elif raw.get("nominal_frame_period_s") is None:
                        nominal = raw.get("frame_period_s")
                    if nominal and dt / hz > 1.5 * float(nominal):
                        rec["dropped_frame_flag"] = True
                        rec["status"] = (rec["status"] + ";interval_gt_1.5x").strip(";")
            prev_ticks = ticks
        else:
            if ticks is None:
                rec["frame_valid"] = False
                rec["status"] = (rec["status"] + ";missing_ticks").strip(";")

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


def normalize_latches(latches: Sequence[dict]) -> list[dict]:
    out = []
    for pos, raw in enumerate(latches):
        rec = {
            "latch_index": _i(raw.get("latch_index"), pos),
            "raw_x": raw.get("raw_x"),
            "raw_y": raw.get("raw_y"),
            "x_unit": raw.get("x_unit") or raw.get("units") or "controller_raw",
            "y_unit": raw.get("y_unit") or raw.get("units") or "controller_raw",
            "edge_state": raw.get("edge_state") or raw.get("edge") or "unknown",
            "valid": bool(raw.get("valid", True)),
            "edge": raw.get("edge") or raw.get("edge_state") or "unknown",
            "status": str(raw.get("status") or ""),
            "source": raw.get("source") or "xps_external_latch",
            "line": _i(raw.get("line")),
            "direction": _i(raw.get("direction")),
            "segment": raw.get("segment") or "",
        }
        if rec["raw_x"] is None or rec["raw_y"] is None:
            rec["valid"] = False
            rec["status"] = (rec["status"] + ";missing_position").strip(";")
        out.append(rec)
    return out


def validate_anchors(frames: list[dict], latches: list[dict], anchors: Sequence[dict] | None):
    """Validate explicit first/last pairing anchors.

    Returns (delta, errors, used_anchors). A valid mapping needs explicit
    anchors spanning both ends, consistent offset, and matching endpoints.
    Count equality alone is never accepted.
    """
    errors: list[str] = []
    if not anchors:
        return None, ["no_pairing_anchor_evidence"], []
    parsed = []
    for a in anchors:
        fi = _i(a.get("frame_index"))
        li = _i(a.get("latch_index"))
        if fi is None or li is None:
            errors.append("anchor_missing_index")
            continue
        parsed.append({"frame_index": fi, "latch_index": li, "kind": a.get("kind") or "anchor", "evidence": a.get("evidence") or ""})
    if len(parsed) < 2:
        errors.append("need_start_and_end_anchors")
        return None, errors, parsed
    deltas = {p["latch_index"] - p["frame_index"] for p in parsed}
    if len(deltas) != 1:
        errors.append("inconsistent_anchor_offset")
        return None, errors, parsed
    delta = next(iter(deltas))
    valid_f = [r for r in frames if r.get("frame_valid")]
    valid_l = [r for r in latches if r.get("valid")]
    if not valid_f or not valid_l:
        errors.append("no_valid_records")
        return None, errors, parsed
    f_min = min(r["frame_index"] for r in valid_f)
    f_max = max(r["frame_index"] for r in valid_f)
    l_min = min(r["latch_index"] for r in valid_l)
    l_max = max(r["latch_index"] for r in valid_l)
    kinds = {p["kind"] for p in parsed}
    # require an anchor at both physical ends (start/end kinds or endpoint indices)
    has_start = any(p["frame_index"] == f_min and p["latch_index"] == l_min for p in parsed) or "start" in kinds
    has_end = any(p["frame_index"] == f_max and p["latch_index"] == l_max for p in parsed) or "end" in kinds
    if not (has_start and has_end):
        errors.append("anchors_do_not_cover_first_and_last")
        return None, errors, parsed
    return delta, errors, parsed


def build_frame_latch_map(frames: list[dict], latches: list[dict], anchors=None):
    delta, errors, used_anchors = validate_anchors(frames, latches, anchors)
    l_by_idx = {r["latch_index"]: r for r in latches}
    rows = []
    for f in frames:
        row = {
            "frame_index": f["frame_index"],
            "saved_index": f.get("saved_index"),
            "filename": f.get("filename"),
            "latch_index": None,
            "pairing_basis": "none",
            "match_valid": False,
            "line": f.get("line"),
            "direction": f.get("direction"),
            "segment": f.get("segment"),
            "validity": "unpaired",
            "reason": "",
        }
        if delta is None:
            row["reason"] = ";".join(errors) or "no_pairing_evidence"
        else:
            l_idx = f["frame_index"] + delta
            l = l_by_idx.get(l_idx)
            if not f.get("frame_valid"):
                row["latch_index"] = l_idx
                row["pairing_basis"] = "anchored_offset"
                row["reason"] = "camera_frame_invalid"
            elif l is None:
                row["latch_index"] = l_idx
                row["reason"] = "missing_latch"
            elif not l.get("valid"):
                row["latch_index"] = l_idx
                row["pairing_basis"] = "anchored_offset"
                row["reason"] = "latch_invalid"
            elif str(l.get("edge_state")).lower() in {"unknown", "", "none", "both"}:
                row["latch_index"] = l_idx
                row["pairing_basis"] = "anchored_offset"
                row["reason"] = "edge_unknown"
            else:
                row["latch_index"] = l_idx
                row["pairing_basis"] = "anchored_offset_with_edge"
                row["match_valid"] = True
                row["validity"] = "paired"
                row["reason"] = ""
        rows.append(row)
    # latch coverage anomalies
    if delta is not None:
        frames_by_l = {f["frame_index"] + delta for f in frames}
        for l in latches:
            if l["latch_index"] not in frames_by_l:
                pass
    return rows, {"delta": delta, "errors": errors, "anchors": used_anchors}


def estimate_motion_rows(
    frames: list[dict],
    latches: list[dict],
    mapping_rows: list[dict],
    *,
    calibration: dict | None = None,
    velocity_by_frame: dict[int, dict] | None = None,
    trajectory_segments: Sequence[dict] | None = None,
):
    """Per-frame motion estimates. Blank unless edge+latency calibrated.

    calibration supports:
      {"calibrated": bool, "edge_known": bool, "edge": "start"|"end",
       "latency_s": float, "x_scale_to_mm": float, "y_scale_to_mm": float,
       "x_offset_mm":float, "y_offset_mm":float, "units_confirmed":bool}
    velocity_by_frame maps frame_index -> {"vx":..., "vy":..., "ax":..., "ay":...,
      "uniform": bool, "method": ...}.
    """
    cal = calibration or {}
    calibrated = bool(cal.get("calibrated") and cal.get("edge_known") and cal.get("units_confirmed"))
    edge = cal.get("edge") or "unknown"
    latency = _f(cal.get("latency_s"), 0.0) or 0.0
    xs = _f(cal.get("x_scale_to_mm"), 1.0) or 1.0
    ys = _f(cal.get("y_scale_to_mm"), 1.0) or 1.0
    xo = _f(cal.get("x_offset_mm"), 0.0) or 0.0
    yo = _f(cal.get("y_offset_mm"), 0.0) or 0.0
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
        v = vel.get(m["frame_index"])
        pos_x = _f(l.get("raw_x"))
        pos_y = _f(l.get("raw_y"))
        if pos_x is None or pos_y is None:
            rec["reason"] = "missing_latch_position"
            out.append(rec)
            continue
        if not calibrated:
            rec["reason"] = "edge_or_latency_or_units_not_calibrated"
            out.append(rec)
            continue
        if edge not in {"start", "end"}:
            rec["reason"] = "edge_not_calibrated"
            out.append(rec)
            continue
        if not v:
            rec["reason"] = "no_velocity_reference"
            out.append(rec)
            continue
        if not v.get("uniform", False):
            rec["reason"] = "nonuniform_pvt_requires_feedback_or_local_fit"
            rec["vx_mm_s"] = v.get("vx", "")
            rec["vy_mm_s"] = v.get("vy", "")
            rec["ax_mm_s2"] = v.get("ax", "")
            rec["ay_mm_s2"] = v.get("ay", "")
            out.append(rec)
            continue
        exp = _f(f.get("exposure_time_actual_s"))
        if exp is None or exp < 0:
            rec["reason"] = "missing_actual_exposure"
            out.append(rec)
            continue
        px = pos_x * xs + xo
        py = pos_y * ys + yo
        vx = _f(v.get("vx"), 0.0) or 0.0
        vy = _f(v.get("vy"), 0.0) or 0.0
        if edge == "start":
            sx, sy = px, py
            cx, cy = px + vx * (exp / 2.0 + latency), py + vy * (exp / 2.0 + latency)
            ex, ey = px + vx * (exp + latency), py + vy * (exp + latency)
        else:
            ex, ey = px, py
            cx, cy = px - vx * (exp / 2.0 + latency), py - vy * (exp / 2.0 + latency)
            sx, sy = px - vx * (exp + latency), py - vy * (exp + latency)
        rec.update({
            "start_x_mm": sx, "start_y_mm": sy,
            "center_x_mm": cx, "center_y_mm": cy,
            "end_x_mm": ex, "end_y_mm": ey,
            "vx_mm_s": vx, "vy_mm_s": vy,
            "ax_mm_s2": _f(v.get("ax"), 0.0), "ay_mm_s2": _f(v.get("ay"), 0.0),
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
    la = normalize_latches(latches or []) if mode == "camera_timestamp_xps_latch" else []
    if mode == "camera_timestamp":
        mapping = [{
            "frame_index": f["frame_index"], "saved_index": f.get("saved_index"),
            "filename": f.get("filename"), "latch_index": None,
            "pairing_basis": "camera_only", "match_valid": False,
            "line": f.get("line"), "direction": f.get("direction"),
            "segment": f.get("segment"), "validity": "not_applicable",
            "reason": "no_latch_in_camera_only_mode",
        } for f in fr]
        anchor_info = {"delta": None, "errors": [], "anchors": []}
    else:
        mapping, anchor_info = build_frame_latch_map(fr, la, anchors)
    estimates = estimate_motion_rows(
        fr, la, mapping, calibration=calibration,
        velocity_by_frame=velocity_by_frame,
    ) if mode == "camera_timestamp_xps_latch" else []

    tick_valid = [f for f in fr if f.get("frame_valid") and f.get("camera_timestamp_ticks") is not None]
    gap_count = sum(1 for f in fr if f.get("dropped_frame_flag"))
    dup_count = 0
    prev = None
    for f in tick_valid:
        t = f["camera_timestamp_ticks"]
        if prev is not None and t == prev:
            dup_count += 1
        prev = t
    latch_valid = [l for l in la if l.get("valid")]
    paired = [m for m in mapping if m.get("match_valid")]
    motion_valid = [m for m in estimates if m.get("motion_valid")]
    errs = list(errors or []) + list(anchor_info.get("errors") or [])
    if mode == "camera_timestamp_xps_latch":
        if len(fr) != len(la):
            errs.append("frame_latch_count_mismatch")
        if anchor_info.get("delta") is None and "no_pairing_anchor_evidence" not in errs:
            errs.append("no_pairing_anchor_evidence")
        # coverage diagnostics, no truncation
        frame_lat = {m["latch_index"] for m in mapping if m.get("latch_index") is not None}
        for l in la:
            if l["latch_index"] not in frame_lat:
                errs.append(f"latch_without_frame:{l['latch_index']}")
    report = {
        "schema": "xps_camera_sync_quality_v1",
        "mode": mode,
        "camera_frames_total": len(fr),
        "camera_frames_valid": len(tick_valid),
        "camera_frames_saved": sum(1 for f in fr if f.get("saved_index") is not None),
        "camera_frames_unsaved": sum(1 for f in fr if f.get("saved_index") is None),
        "camera_gap_flags": gap_count,
        "camera_duplicate_ticks": dup_count,
        "latch_records": len(la),
        "latch_valid": len(latch_valid),
        "paired_frames": len(paired),
        "unpaired_frames": len(mapping) - len(paired),
        "motion_estimates_valid": len(motion_valid),
        "frame_latch_count_match": len(fr) == len(la) if mode == "camera_timestamp_xps_latch" else None,
        "pairing_delta": anchor_info.get("delta"),
        "anchor_count": len(anchor_info.get("anchors") or []),
        "anchors": anchor_info.get("anchors") or [],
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
    ]
    _write_csv(out / "camera_frames.csv", fr, frame_fields)
    latch_fields = [
        "latch_index", "raw_x", "raw_y", "x_unit", "y_unit", "edge_state",
        "edge", "valid", "status", "source", "line", "direction", "segment",
    ]
    _write_csv(out / "xps_external_latch.csv", la, latch_fields)
    map_fields = [
        "frame_index", "saved_index", "filename", "latch_index",
        "pairing_basis", "match_valid", "line", "direction", "segment",
        "validity", "reason",
    ]
    _write_csv(out / "frame_position_map.csv", mapping, map_fields)
    est_fields = [
        "frame_index", "saved_index", "filename", "latch_index",
        "start_x_mm", "start_y_mm", "center_x_mm", "center_y_mm",
        "end_x_mm", "end_y_mm", "vx_mm_s", "vy_mm_s", "ax_mm_s2", "ay_mm_s2",
        "displacement_x_mm", "displacement_y_mm", "calibration_latency_s",
        "edge", "method", "motion_valid", "reason",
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
