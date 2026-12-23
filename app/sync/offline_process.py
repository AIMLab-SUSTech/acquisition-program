"""Independent offline pairing / motion processing CLI.

Inputs: an existing raw ``sync/`` directory (real 7-file format), a processing
JSON (calibration, anchors, optional pairing scope and velocity source), and a
new output directory.  Raw inputs are copied unchanged to ``raw_input/`` and
the output retains calibration/velocity versions and SHA-256 provenance.

This module never opens a camera, XPS connection, or any hardware.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .pipeline import SYNC_FILES, write_sync_outputs

PROCESS_VERSION = "sync_offline_process_v1"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _resolve_ref(config: dict, key: str, config_dir: Path, default=None):
    if key in config and config[key] is not None:
        return config[key]
    file_key = f"{key}_file"
    if config.get(file_key):
        p = Path(config[file_key])
        if not p.is_absolute():
            p = config_dir / p
        return _read_json(p)
    return default


def _csv_rows(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _h5_target_parts(filename: str):
    text = str(filename or "").strip()
    row = None
    if "#row=" in text:
        target, row_s = text.rsplit("#row=", 1)
        try:
            row = int(row_s.strip())
        except ValueError:
            row = None
    else:
        target = text
    target = target.strip()
    if not target or not target.lower().endswith((".h5", ".hdf5")):
        return "", None
    return target, row


def _h5_resolve(raw: Path, value: str) -> Path:
    p = Path(str(value).strip().replace("\\", "/"))
    return p if p.is_absolute() else (raw / p)


def _annotate_h5_row_validation(raw: Path, raw_acq: dict, cfg: dict, frames: list[dict]) -> dict:
    """Per-frame H5 file identity and row validation.

    Explicit ``h5_path`` never silently falls back to a default file.  A
    per-frame ``h5_path_map`` (plus optional migration evidence) is the only
    supported way to record an explicitly relocated source file.  When no H5
    image is available at all (no-image replay), pairing/motion may remain
    valid but file verification/export readiness stays false.
    """
    import h5py

    explicit_value = None
    for val in (cfg.get("h5_path"), raw_acq.get("h5_path"), raw_acq.get("h5_file")):
        if isinstance(val, str) and val.strip():
            explicit_value = val.strip()
            break
    explicit_provided = explicit_value is not None
    explicit_path = _h5_resolve(raw, explicit_value) if explicit_provided else None
    explicit_missing = bool(explicit_provided and (explicit_path is None or not explicit_path.is_file()))

    path_map = {}
    raw_map = cfg.get("h5_path_map")
    if raw_map is None:
        raw_map = raw_acq.get("h5_path_map")
    if isinstance(raw_map, dict):
        path_map = {str(k).strip().replace("\\", "/"): str(v).strip() for k, v in raw_map.items() if v}
    migration_evidence = cfg.get("h5_path_migration_evidence") or raw_acq.get("h5_path_migration_evidence")

    target_basenames = set()
    for frame in frames:
        target, _row = _h5_target_parts(frame.get("filename"))
        if target:
            target_basenames.add(Path(target).name.lower())
    environment_present = bool(explicit_provided or path_map)
    for basename in target_basenames:
        if (raw / basename).is_file() or (raw.parent / basename).is_file():
            environment_present = True
            break

    file_cache: dict[str, dict] = {}
    seen_errors = set()
    info_errors = []
    status_counts = {}
    verified_frames = 0
    failed_frames = 0
    unavailable_frames = 0

    def add_error(msg):
        if msg not in seen_errors:
            seen_errors.add(msg)
            info_errors.append(msg)

    def inspect_file(path: Path):
        key = str(path)
        if key in file_cache:
            return file_cache[key]
        entry = {"path": key, "exists": path.is_file(), "row_count": None, "error": None}
        if entry["exists"]:
            try:
                with h5py.File(path, "r") as f:
                    if "data" not in f:
                        raise ValueError("H5 dataset 'data' not found")
                    entry["row_count"] = int(f["data"].shape[0])
            except Exception as exc:
                entry["error"] = str(exc)
        file_cache[key] = entry
        return entry

    def canonical_path(path: Path) -> str:
        try:
            return str(path.resolve()).replace("\\", "/").lower()
        except OSError:
            return str(path).replace("\\", "/").lower()

    for frame in frames:
        target, row_from_name = _h5_target_parts(frame.get("filename"))
        target_norm = target.replace("\\", "/")
        target_path = Path(target_norm)
        target_has_dir = len(target_path.parts) > 1
        expected_target_path = (
            target_path if target_path.is_absolute() else raw / target_path
        )
        frame["h5_expected_file"] = target_norm
        frame["h5_path_migrated"] = False
        frame["h5_resolved_file"] = ""
        frame["h5_file_verified"] = None
        frame["h5_validation_status"] = "not_h5_target"
        frame["h5_row_count"] = None
        frame["h5_file_checked"] = ""
        if not target:
            continue
        basename = target_path.name
        base_lower = basename.lower()
        map_value = None
        for key in (target_norm, basename, base_lower):
            for mk, mv in path_map.items():
                if mk.replace("\\", "/").lower() == str(key).lower():
                    map_value = mv
                    break
            if map_value:
                break
        row_index = frame.get("saved_index")
        try:
            row_index = int(str(row_index).strip()) if row_index not in (None, "") else None
        except ValueError:
            row_index = None
        if row_index is None:
            row_index = row_from_name

        migrated = False
        resolved = None
        if map_value is not None:
            resolved = _h5_resolve(raw, map_value)
            migrated = True
        elif explicit_provided:
            if explicit_missing:
                frame["h5_resolved_file"] = str(explicit_path)
                frame["h5_file_verified"] = False
                frame["h5_validation_status"] = "explicit_h5_path_missing"
                failed_frames += 1
                status_counts["explicit_h5_path_missing"] = status_counts.get("explicit_h5_path_missing", 0) + 1
                add_error(f"h5_explicit_path_missing:{explicit_path}")
                continue
            if target_has_dir:
                if canonical_path(explicit_path) != canonical_path(expected_target_path):
                    frame["h5_resolved_file"] = str(explicit_path)
                    frame["h5_file_verified"] = False
                    frame["h5_validation_status"] = "h5_file_identity_mismatch"
                    failed_frames += 1
                    status_counts["h5_file_identity_mismatch"] = status_counts.get("h5_file_identity_mismatch", 0) + 1
                    add_error(
                        f"h5_file_identity_mismatch:expected={target_norm},resolved={explicit_path}"
                    )
                    continue
            elif explicit_path.name.lower() != base_lower:
                frame["h5_resolved_file"] = str(explicit_path)
                frame["h5_file_verified"] = False
                frame["h5_validation_status"] = "h5_file_identity_mismatch"
                failed_frames += 1
                status_counts["h5_file_identity_mismatch"] = status_counts.get("h5_file_identity_mismatch", 0) + 1
                add_error(
                    f"h5_file_identity_mismatch:expected={basename},resolved={explicit_path.name}"
                )
                continue
            resolved = explicit_path
        else:
            if target_has_dir:
                if expected_target_path.is_file():
                    resolved = expected_target_path
                else:
                    frame["h5_file_verified"] = False
                    frame["h5_validation_status"] = "h5_file_missing"
                    failed_frames += 1
                    status_counts["h5_file_missing"] = status_counts.get("h5_file_missing", 0) + 1
                    add_error(f"h5_file_missing:{target_norm}")
                    continue
            else:
                for candidate in (raw / basename, raw.parent / basename):
                    if candidate.is_file():
                        resolved = candidate
                        break
                if resolved is None:
                    if environment_present:
                        frame["h5_file_verified"] = False
                        frame["h5_validation_status"] = "h5_file_missing"
                        failed_frames += 1
                        status_counts["h5_file_missing"] = status_counts.get("h5_file_missing", 0) + 1
                        add_error(f"h5_file_missing:{basename}")
                    else:
                        frame["h5_file_verified"] = False
                        frame["h5_validation_status"] = "not_available"
                        unavailable_frames += 1
                        status_counts["not_available"] = status_counts.get("not_available", 0) + 1
                    continue
        frame["h5_resolved_file"] = str(resolved)
        frame["h5_file_checked"] = str(resolved)
        frame["h5_path_migrated"] = migrated
        if not migrated and resolved.name.lower() != base_lower:
            frame["h5_file_verified"] = False
            frame["h5_validation_status"] = "h5_file_identity_mismatch"
            failed_frames += 1
            status_counts["h5_file_identity_mismatch"] = status_counts.get("h5_file_identity_mismatch", 0) + 1
            add_error(f"h5_file_identity_mismatch:expected={basename},resolved={resolved.name}")
            continue
        if not migrated and target_has_dir:
            if canonical_path(resolved) != canonical_path(expected_target_path):
                frame["h5_file_verified"] = False
                frame["h5_validation_status"] = "h5_file_identity_mismatch"
                failed_frames += 1
                status_counts["h5_file_identity_mismatch"] = status_counts.get("h5_file_identity_mismatch", 0) + 1
                add_error(
                    f"h5_file_identity_mismatch:expected={target_norm},resolved={resolved}"
                )
                continue
        entry = inspect_file(resolved)
        frame["h5_row_count"] = entry.get("row_count") if entry.get("row_count") is not None else -1
        if not entry.get("exists"):
            frame["h5_file_verified"] = False
            frame["h5_validation_status"] = "h5_file_missing"
            failed_frames += 1
            status_counts["h5_file_missing"] = status_counts.get("h5_file_missing", 0) + 1
            add_error(f"h5_file_missing:{resolved}")
            continue
        if entry.get("error"):
            frame["h5_file_verified"] = False
            frame["h5_validation_status"] = "h5_file_read_error"
            failed_frames += 1
            status_counts["h5_file_read_error"] = status_counts.get("h5_file_read_error", 0) + 1
            add_error(f"h5_file_read_error:{resolved}:{entry['error']}")
            continue
        count = entry.get("row_count")
        if row_index is None or row_index < 0 or row_index >= count:
            frame["h5_file_verified"] = False
            frame["h5_validation_status"] = "h5_row_out_of_range"
            failed_frames += 1
            status_counts["h5_row_out_of_range"] = status_counts.get("h5_row_out_of_range", 0) + 1
            add_error(f"h5_row_out_of_range:{basename}:{row_index}:rows={count}")
            continue
        frame["h5_file_verified"] = True
        frame["h5_validation_status"] = "h5_verified_migrated" if migrated else "h5_verified"
        verified_frames += 1
        status_counts[frame["h5_validation_status"]] = status_counts.get(
            frame["h5_validation_status"], 0
        ) + 1

    if failed_frames:
        overall_status = "failed"
    elif verified_frames and not unavailable_frames:
        overall_status = "verified"
    elif verified_frames:
        overall_status = "partial"
    elif unavailable_frames:
        overall_status = "not_available"
    elif explicit_provided:
        overall_status = "failed"
    else:
        overall_status = "not_applicable"
    return {
        "checked": bool(verified_frames or failed_frames or explicit_provided),
        "status": overall_status,
        "explicit_h5_path": explicit_value,
        "explicit_h5_path_missing": explicit_missing,
        "h5_path_map": path_map,
        "migration_evidence": migration_evidence,
        "environment_present": environment_present,
        "targets": sorted(target_basenames),
        "files": list(file_cache.values()),
        "verified_frames": verified_frames,
        "failed_frames": failed_frames,
        "unavailable_frames": unavailable_frames,
        "status_counts": status_counts,
        "errors": info_errors,
        "row_count": next((v.get("row_count") for v in file_cache.values() if v.get("row_count") is not None), None),
        "error": info_errors[0] if info_errors else None,
    }


def _load_velocity(source: dict | None, config_dir: Path) -> tuple[dict, dict]:
    """Load velocity provider.  Returns (by_frame, metadata)."""
    if not source:
        return {}, {"type": "none", "version": None, "path": None}
    if not isinstance(source, dict):
        raise ValueError("velocity_source must be an object")
    stype = str(source.get("type") or "").strip().lower()
    meta = {
        "type": stype,
        "path": source.get("path"),
        "version": source.get("version"),
        "method": source.get("method"),
        "note": source.get("note"),
    }
    if stype in {"", "none"}:
        return {}, meta
    p = source.get("path")
    if not p:
        raise ValueError("velocity_source.path is required")
    path = Path(p)
    if not path.is_absolute():
        path = config_dir / path
    meta["resolved_path"] = str(path)
    if not path.is_file():
        raise FileNotFoundError(f"velocity source not found: {path}")
    meta["sha256"] = _sha256(path)
    by_frame: dict[int, dict] = {}
    if stype == "csv":
        for row in _csv_rows(path):
            try:
                fi = int(str(row.get("frame_index", "")).strip())
            except ValueError as exc:
                raise ValueError(f"invalid velocity frame_index: {row}") from exc
            rec: dict[str, Any] = {}
            for key in ("vx", "vy", "ax", "ay"):
                raw = row.get(key)
                if raw is not None and str(raw).strip() != "":
                    rec[key] = raw
            if "uniform" in row and str(row.get("uniform") or "").strip() != "":
                u = str(row.get("uniform")).strip().lower()
                if u not in {"true", "false"}:
                    raise ValueError(f"invalid velocity uniform bool: {row.get('uniform')!r}")
                rec["uniform"] = u == "true"
            if fi in by_frame:
                raise ValueError(f"duplicate velocity frame_index: {fi}")
            by_frame[fi] = rec
    elif stype == "json":
        data = _read_json(path)
        if isinstance(data, list):
            items = []
            for row in data:
                if not isinstance(row, dict) or "frame_index" not in row:
                    raise ValueError("json velocity rows require frame_index")
                items.append((int(row["frame_index"]), row))
        elif isinstance(data, dict):
            raw_items = data.get("velocity_by_frame", data)
            if not isinstance(raw_items, dict):
                raise ValueError("json velocity source must be an object or list")
            items = []
            for k, row in raw_items.items():
                if not isinstance(row, dict):
                    raise ValueError("json velocity row must be an object")
                items.append((int(k), row))
        else:
            raise ValueError("json velocity source must be an object or list")
        for fi, row in items:
            if fi in by_frame:
                raise ValueError(f"duplicate velocity frame_index: {fi}")
            by_frame[fi] = dict(row)
    else:
        raise ValueError(f"unsupported velocity source type: {stype}")
    return by_frame, meta


def _load_processing_config(config_path: Path) -> tuple[dict, dict]:
    cfg = _read_json(config_path)
    if not isinstance(cfg, dict):
        raise ValueError("processing config must be a JSON object")
    cdir = config_path.parent
    calibration = _resolve_ref(cfg, "calibration", cdir, {})
    anchors = _resolve_ref(cfg, "anchors", cdir, None)
    pairing_scope = _resolve_ref(cfg, "pairing_scope", cdir, None)
    if calibration is None:
        calibration = {}
    config_errors = []
    top_version = cfg.get("calibration_version")
    inner_version = (
        calibration.get("version") or calibration.get("calibration_version")
        if isinstance(calibration, dict) else None
    )
    if top_version not in (None, "") and inner_version not in (None, ""):
        if str(top_version).strip() != str(inner_version).strip():
            config_errors.append(
                f"calibration_version_mismatch:top={top_version},inner={inner_version}"
            )
    elif top_version not in (None, "") and inner_version in (None, ""):
        config_errors.append("calibration_version_inner_missing")
    if config_errors and isinstance(calibration, dict):
        calibration = dict(calibration)
        calibration["_config_errors"] = list(config_errors)
    if anchors is not None and not isinstance(anchors, list):
        raise ValueError("anchors must be a list")
    if pairing_scope is not None and not isinstance(pairing_scope, dict):
        raise ValueError("pairing_scope must be an object")
    velocity_by_frame, velocity_meta = _load_velocity(cfg.get("velocity_source"), cdir)
    meta = {
        "config_path": str(config_path),
        "config_sha256": _sha256(config_path),
        "calibration_version": cfg.get("calibration_version")
            or (calibration.get("version") if isinstance(calibration, dict) else None),
        "velocity_source": velocity_meta,
        "anchors": anchors,
        "pairing_scope": pairing_scope,
        "calibration": calibration,
        "raw_anchor_count": len(anchors or []),
        "config_errors": list(config_errors),
        "calibration_version_top": top_version,
        "calibration_version_inner": inner_version,
    }
    return cfg, {
        "calibration": calibration,
        "anchors": anchors,
        "pairing_scope": pairing_scope,
        "velocity_by_frame": velocity_by_frame,
        "meta": meta,
    }


def process_offline(
    raw_dir: str | Path,
    out_dir: str | Path,
    config_path: str | Path,
    *,
    force: bool = False,
) -> dict:
    """Process an existing raw sync directory into a new output directory."""
    raw = Path(raw_dir).resolve()
    out = Path(out_dir).resolve()
    cfg_path = Path(config_path).resolve()
    if raw == out:
        raise ValueError("output directory must differ from raw input directory")
    if not raw.is_dir():
        raise FileNotFoundError(f"raw sync directory not found: {raw}")
    if not cfg_path.is_file():
        raise FileNotFoundError(f"processing config not found: {cfg_path}")
    if out.exists() and any(out.iterdir()) and not force:
        raise FileExistsError(f"output directory exists and is not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    cfg, loaded = _load_processing_config(cfg_path)
    meta = loaded["meta"]

    raw_files = {}
    for name in SYNC_FILES:
        p = raw / name
        if not p.is_file():
            raise FileNotFoundError(f"raw sync file missing: {p}")
        raw_files[name] = {"path": str(p), "sha256": _sha256(p), "bytes": p.stat().st_size}
    # Preserve the seven raw files byte-for-byte before writing new outputs.
    raw_copy = out / "raw_input"
    raw_copy.mkdir(parents=True, exist_ok=True)
    for name in SYNC_FILES:
        shutil.copy2(raw / name, raw_copy / name)

    raw_acq = _read_json(raw / "acquisition_config.json")
    if not isinstance(raw_acq, dict):
        raw_acq = {}
    mode = str(cfg.get("mode") or raw_acq.get("sync_mode") or "").strip()
    if mode not in {"camera_timestamp", "camera_timestamp_xps_latch"}:
        raise ValueError(f"cannot determine sync mode from config/raw acquisition_config: {mode!r}")
    frames = _csv_rows(raw / "camera_frames.csv")
    latches = _csv_rows(raw / "xps_external_latch.csv")
    h5_validation = _annotate_h5_row_validation(raw, raw_acq, cfg, frames)
    proc_errors: list[str] = list(h5_validation.get("errors") or [])
    latch_capacity_info = None
    if mode == "camera_timestamp_xps_latch":
        latch_cfg = raw_acq.get("latch") or {}
        if isinstance(latch_cfg, dict):
            nb_raw = latch_cfg.get("nb_points")
            try:
                nb_cap = int(str(nb_raw).strip()) if nb_raw not in (None, "") else None
            except (TypeError, ValueError):
                nb_cap = None
            if nb_cap is not None:
                latch_capacity_info = {
                    "configured_nb_points": nb_cap,
                    "rows_in_raw_file": len(latches),
                }
                if len(latches) > nb_cap:
                    msg = (
                        "latch_rows_exceed_configured_nb_points:"
                        f"{len(latches)}>{nb_cap}"
                    )
                    proc_errors.append(msg)
                    for row in latches:
                        row["valid"] = "False"
                        row["status"] = (
                            (row.get("status") or "") + ";capacity_overflow"
                        ).strip(";")
    nominal_period = cfg.get("nominal_frame_period_s")
    if nominal_period is None:
        cam = raw_acq.get("camera_config") or {}
        nominal_period = cam.get("frame_period_actual_s") if isinstance(cam, dict) else None

    output_config = dict(raw_acq)
    output_config.update({
        "sync_mode": mode,
        "offline_processing": {
            "schema": PROCESS_VERSION,
            "source_raw_dir": str(raw),
            "raw_files": raw_files,
            "config_path": str(cfg_path),
            "config_sha256": meta["config_sha256"],
            "calibration_version": meta["calibration_version"],
            "velocity_source": meta["velocity_source"],
            "anchors": loaded["anchors"],
            "pairing_scope": loaded["pairing_scope"],
            "calibration": loaded["calibration"],
            "latch_capacity": latch_capacity_info,
            "capacity_errors": list(proc_errors),
            "h5_validation": h5_validation,
            "config_errors": list(meta.get("config_errors") or []),
            "calibration_version_top": meta.get("calibration_version_top"),
            "calibration_version_inner": meta.get("calibration_version_inner"),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "note": "Raw inputs preserved in raw_input/; this directory is a derived output.",
        },
    })
    report = write_sync_outputs(
        out,
        mode=mode,
        config=output_config,
        frames=frames,
        latches=latches if mode == "camera_timestamp_xps_latch" else [],
        anchors=loaded["anchors"],
        pairing_scope=loaded["pairing_scope"],
        calibration=loaded["calibration"],
        velocity_by_frame=loaded["velocity_by_frame"],
        nominal_frame_period_s=float(nominal_period) if nominal_period not in (None, "") else None,
        errors=proc_errors,
        conclusion=("camera_timestamp_only" if mode == "camera_timestamp" else None),
    )
    # Add offline provenance to the report too (pipeline report is already written).
    qpath = out / "sync_quality_report.json"
    q = _read_json(qpath)
    q["offline_processing"] = {
        "schema": PROCESS_VERSION,
        "source_raw_dir": str(raw),
        "config_sha256": meta["config_sha256"],
        "calibration_version": meta["calibration_version"],
        "velocity_source": meta["velocity_source"],
        "raw_preserved_in": "raw_input/",
        "latch_capacity": latch_capacity_info,
        "capacity_errors": list(proc_errors),
        "h5_validation": h5_validation,
        "config_errors": list(meta.get("config_errors") or []),
        "calibration_version_top": meta.get("calibration_version_top"),
        "calibration_version_inner": meta.get("calibration_version_inner"),
    }
    qpath.write_text(json.dumps(q, ensure_ascii=False, indent=2), encoding="utf-8")
    out_hashes = {
        name: {"sha256": _sha256(out / name), "bytes": (out / name).stat().st_size}
        for name in SYNC_FILES
    }
    manifest = {
        "schema": PROCESS_VERSION,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_raw_dir": str(raw),
        "raw_files": raw_files,
        "output_files": out_hashes,
        "config_sha256": meta["config_sha256"],
        "calibration_version": meta["calibration_version"],
        "velocity_source": meta["velocity_source"],
        "anchors": loaded["anchors"],
        "pairing_scope": loaded["pairing_scope"],
        "calibration": loaded["calibration"],
        "latch_capacity": latch_capacity_info,
        "capacity_errors": list(proc_errors),
        "h5_validation": h5_validation,
        "config_errors": list(meta.get("config_errors") or []),
        "calibration_version_top": meta.get("calibration_version_top"),
        "calibration_version_inner": meta.get("calibration_version_inner"),
    }
    (out / "offline_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Offline pairing/motion processing for raw 7-file sync/ captures"
    )
    ap.add_argument("raw_dir", help="existing raw sync directory (7 files)")
    ap.add_argument("out_dir", help="new output directory")
    ap.add_argument("--config", required=True, help="processing config JSON")
    ap.add_argument("--force", action="store_true", help="allow existing non-empty out_dir")
    args = ap.parse_args(argv)
    try:
        report = process_offline(
            args.raw_dir, args.out_dir, args.config, force=args.force
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "frames": report.get("camera_frames_total"),
        "latches": report.get("latch_records"),
        "paired_frames": report.get("paired_frames"),
        "motion_estimates_valid": report.get("motion_estimates_valid"),
        "errors": report.get("errors"),
        "out_dir": str(Path(args.out_dir).resolve()),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
