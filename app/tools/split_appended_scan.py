"""按确认的会话边界拆分被多次“追加”写坏的 scandata.h5。

只读源文件，默认不写任何文件；只有显式给出边界（或每段帧数）才生成副本。
副本默认独占创建（已存在则报错），用 ``--overwrite`` 才覆盖。

用法：
    # 1) 预览（默认，不写文件）
    python tools/split_appended_scan.py <scandata.h5>

    # 2) 按确认边界生成副本（边界含首尾，左闭右开）
    python tools/split_appended_scan.py <scandata.h5> --boundaries 0,5,9 --out recovered

    # 3) 已知每段扫描帧数
    python tools/split_appended_scan.py <scandata.h5> --frames-per-scan 5 --out recovered

    # 4) 覆盖已存在的副本（谨慎）
    python tools/split_appended_scan.py <scandata.h5> --boundaries 0,5,9 --overwrite
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone

import h5py
import numpy as np

ORIGIN_TOL = 1e-6  # mm，判定“回到扫描原点”
FRAME_KEYS = ("frame_time_s", "frame_exposure_s", "t_detect_s", "stage_x_mm", "stage_y_mm")


def origin_hits(x: np.ndarray, y: np.ndarray, tol: float = ORIGIN_TOL) -> list[int]:
    """所有回到原点的帧号（仅作候选，扫描本身可能多次经过原点）。"""
    return [
        int(i) for i in range(len(x))
        if abs(float(x[i])) <= tol and abs(float(y[i])) <= tol
    ]


def frames_per_scan(total: int, per_scan: int) -> list[int]:
    if per_scan <= 0:
        raise ValueError("--frames-per-scan 必须为正整数")
    bounds = list(range(0, total, per_scan))
    if bounds[-1] != total:
        bounds.append(total)
    return bounds


def validate_boundaries(bounds: list[int], total: int) -> None:
    if len(bounds) < 2:
        raise ValueError("至少需要两个边界")
    if bounds[0] != 0:
        raise ValueError("第一个边界必须是 0")
    if bounds[-1] != total:
        raise ValueError(f"最后一个边界必须等于总帧数 {total}")
    if any(b <= a for a, b in zip(bounds, bounds[1:])):
        raise ValueError("边界必须严格递增")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _copy_trace(src, dst, a: int, b: int, frame_ids=None) -> dict:
    """按副本实际保留的 frame_id 筛选轨迹；无法分配帧号时不生成组。

    副本保留的是源文件的全局 ``frame_id``（不一定等于文件内位置），
    因此必须用 ``frame_id[a:b]`` 的集合筛 ``frame_idx``；否则对副本再次
    拆分时会把位置当成帧号，串到别的段的轨迹。
    """
    if "position_trace" not in src:
        return {"copied": False, "samples": 0,
                "reason": "source has no position_trace"}
    sg = src["position_trace"]
    if "t_s" not in sg:
        return {"copied": False, "samples": 0, "reason": "source trace has no t_s"}
    if "frame_idx" not in sg:
        # 没有帧映射就无法把采样分配给帧，宁可标记不可用，也不输出看似可用的空轨迹
        return {"copied": False, "samples": 0,
                "reason": "source trace lacks frame_idx (cannot assign frames)"}
    t_s = np.asarray(sg["t_s"][:], dtype=np.float64)
    n = int(t_s.size)
    idx = np.asarray(sg["frame_idx"][:], dtype=np.int32)
    if idx.size != n:
        return {"copied": False, "samples": 0,
                "reason": "source trace frame_idx length mismatch"}
    if frame_ids is not None and len(frame_ids) >= b:
        segment_ids = np.asarray(frame_ids[a:b])
    else:
        segment_ids = np.arange(a, b, dtype=np.int64)
    keep = np.isin(idx, segment_ids)
    kept = int(np.count_nonzero(keep))
    if kept == 0:
        return {"copied": False, "samples": 0,
                "reason": "no trace samples match this segment's frame_id"}

    group = dst.create_group("position_trace")
    sample_keys = [k for k in sg.keys() if k not in FRAME_KEYS and k != "frame_idx"]
    for key in sample_keys:
        values = np.asarray(sg[key][:])
        if values.shape[:1] == (n,):
            values = values[keep]
        group.create_dataset(key, data=values)
    group.create_dataset("frame_idx", data=idx[keep].astype(np.int32))

    for key in FRAME_KEYS:
        if key not in sg:
            continue
        values = np.asarray(sg[key][:])
        if values.ndim == 1:
            values = values[min(a, values.size): min(b, values.size)]
        group.create_dataset(key, data=values)

    for key in sg.attrs:
        try:
            group.attrs[key] = sg.attrs[key]
        except Exception:  # noqa: BLE001
            pass
    mapped = set(int(v) for v in idx[keep] if v >= 0)
    intensity_ids = set(int(v) for v in segment_ids)
    covered = mapped & intensity_ids
    unassigned = int(np.count_nonzero(idx[keep] < 0))
    group.attrs["frame_index_scope"] = "file"
    group.attrs["frame_index_base"] = int(min(intensity_ids)) if intensity_ids else int(a)
    group.attrs["available"] = True
    group.attrs["n_samples"] = kept
    group.attrs["frames_with_trace"] = len(covered)
    group.attrs["covers_all_frames"] = bool(
        intensity_ids and covered == intensity_ids
    )
    group.attrs["truncated"] = bool(sg.attrs.get("truncated", False)) or unassigned > 0
    group.attrs["split_dropped_samples"] = int(n - kept)
    group.attrs["split_unassigned_samples"] = unassigned
    return {
        "copied": True, "samples": kept, "unassigned": unassigned,
        "frames_with_trace": len(covered),
        "covered_all": bool(intensity_ids and covered == intensity_ids),
        "segment_ids": int(len(intensity_ids)),
        "reason": "",
    }


def _copy_sessions(src, dst, a: int, b: int) -> list[dict]:
    if "sessions" not in src:
        return []
    group = dst.require_group("sessions")
    out = []
    index = 0
    for name in sorted(src["sessions"].keys()):
        sub = src["sessions"][name]
        start = int(sub.attrs.get("start_frame", -1))
        end = int(sub.attrs.get("end_frame", -1))
        if start < 0 or end < 0 or start >= b or end <= a:
            continue
        local_start = max(start, a) - a
        local_end = min(end, b) - a
        copy = group.create_group(f"session_{index:03d}")
        for key in sub.attrs:
            try:
                copy.attrs[key] = sub.attrs[key]
            except Exception:  # noqa: BLE001
                pass
        copy.attrs["start_frame"] = int(local_start)
        copy.attrs["end_frame"] = int(local_end)
        copy.attrs["frames"] = int(local_end - local_start)
        copy.attrs["source_start_frame"] = int(start)
        copy.attrs["source_end_frame"] = int(end)
        copy.attrs["split_partial"] = bool(start < a or end > b)
        out.append({"source": name, "start": local_start, "end": local_end})
        index += 1
    group.attrs["count"] = index
    return out


def split_file(path: str, out_dir: str, boundaries: list[int],
               source_total: int, overwrite: bool = False) -> dict:
    path = os.path.abspath(path)
    out_dir = os.path.abspath(out_dir)
    validate_boundaries(boundaries, source_total)
    os.makedirs(out_dir, exist_ok=True)
    report = {
        "source": path,
        "out_dir": out_dir,
        "source_total_frames": int(source_total),
        "boundaries": [int(b) for b in boundaries],
        "applied": True,
        "overwrite": bool(overwrite),
        "sessions": [],
        "notes": [
            "按确认边界拆分；源文件未修改。",
            "frame_id 与轨迹 frame_idx 保留源文件全局编号，frame_id_offset 给出起点。",
        ],
    }

    with h5py.File(path, "r") as src:
        frame_ids = src["frame_id"][:] if "frame_id" in src else None
        frame_times = src["frame_time_s"][:] if "frame_time_s" in src else None

        for index, (a, b) in enumerate(zip(boundaries, boundaries[1:]), start=1):
            out_path = os.path.join(out_dir, f"scandata_session{index}.h5")
            mode = "w" if overwrite else "x"
            with h5py.File(out_path, mode) as dst:
                data = src["data"][a:b]
                dst.create_dataset(
                    "data", data=data, chunks=(1,) + data.shape[1:],
                    compression="gzip", shuffle=True,
                )
                for key in ("x", "y"):
                    if key in src:
                        dst.create_dataset(
                            key, data=src[key][a:b], chunks=(1,), compression="gzip"
                        )
                if frame_ids is not None:
                    dst.create_dataset("frame_id", data=frame_ids[a:b])
                if frame_times is not None:
                    dst.create_dataset("frame_time_s", data=frame_times[a:b])
                for key in src.attrs:
                    try:
                        dst.attrs[key] = src.attrs[key]
                    except Exception:  # noqa: BLE001
                        pass

                trace_info = _copy_trace(src, dst, a, b, frame_ids)
                session_copies = _copy_sessions(src, dst, a, b)

                # 轨迹相关根属性必须从副本实际内容重算，不能沿用源文件的“可用”；
                # 覆盖状态按“本副本保留的 frame_id 中实际获得轨迹的帧”计算。
                if trace_info["copied"]:
                    kept_idx = np.asarray(
                        dst["position_trace"]["frame_idx"][:], dtype=np.int32
                    )
                    valid = kept_idx[kept_idx >= 0]
                    dst.attrs["fly_trace_available"] = 1
                    dst.attrs["fly_trace_reason"] = ""
                    dst.attrs["fly_trace_samples"] = int(trace_info["samples"])
                    dst.attrs["fly_trace_frames_with_trace"] = int(
                        trace_info["frames_with_trace"]
                    )
                    dst.attrs["fly_trace_covers_frames"] = (
                        1 if trace_info["covered_all"] else 0
                    )
                    dst.attrs["fly_trace_frame_max_idx"] = (
                        int(valid.max()) if valid.size else -1
                    )
                else:
                    dst.attrs["fly_trace_available"] = 0
                    dst.attrs["fly_trace_reason"] = (
                        f"split: {trace_info['reason'] or 'no trace in this range'}"
                    )
                    dst.attrs["fly_trace_samples"] = 0
                    dst.attrs["fly_trace_frames_with_trace"] = 0
                    dst.attrs["fly_trace_rate_hz"] = 0.0
                    dst.attrs["fly_trace_covers_frames"] = 0
                    dst.attrs["fly_trace_frame_max_idx"] = -1
                    dst.attrs["fly_trace_source"] = "none"

                lengths = {}
                for key in ("data", "x", "y", "frame_id", "frame_time_s"):
                    lengths[key] = int(dst[key].shape[0]) if key in dst else None
                values = [v for v in lengths.values() if v is not None]
                consistent = bool(values) and len(set(values)) == 1
                dst.attrs["frame_count"] = int(b - a)
                dst.attrs["length_check"] = "ok" if consistent else "mismatch"
                dst.attrs["missing_nodes"] = ",".join(
                    k for k, v in lengths.items() if v is None
                ) or "none"
                dst.attrs["split_applied"] = True
                dst.attrs["recovered_from"] = path
                dst.attrs["recovered_utc"] = _utc_now()
                dst.attrs["session_index"] = index
                dst.attrs["session_frames"] = int(b - a)
                dst.attrs["source_total_frames"] = int(source_total)
                dst.attrs["source_session_starts"] = [int(x) for x in boundaries[:-1]]
                dst.attrs["frame_id_scope"] = "file"
                # 副本保留全局 frame_id，偏移必须取副本第一个真实帧号，
                # 不能用分段下标（对副本再次拆分时两者不相等）。
                first_frame_id = (
                    int(frame_ids[a])
                    if frame_ids is not None and len(frame_ids) > a
                    else int(a)
                )
                dst.attrs["frame_id_offset"] = first_frame_id
                dst.attrs["recovery_note"] = (
                    "按确认边界切分；frame_id/轨迹帧号保留源全局编号；原文件未修改。"
                )
            report["sessions"].append({
                "index": index, "start": int(a), "end": int(b),
                "frames": int(b - a), "file": out_path,
                "trace": trace_info, "source_sessions": session_copies,
            })

    report_path = os.path.join(out_dir, "split_report.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    report["report"] = report_path
    return report


def preview(path: str) -> dict:
    with h5py.File(path, "r") as f:
        x = f["x"][:]
        y = f["y"][:]
        total = int(f["data"].shape[0]) if "data" in f else 0
        hits = origin_hits(x, y)
        appended_from = f.attrs.get("appended_from_frame")
        sessions = []
        if "sessions" in f:
            for name in sorted(f["sessions"].keys()):
                sub = f["sessions"][name]
                sessions.append({
                    "name": name,
                    "start": int(sub.attrs.get("start_frame", -1)),
                    "end": int(sub.attrs.get("end_frame", -1)),
                    "frames": int(sub.attrs.get("frames", 0)),
                    "status": str(sub.attrs.get("status", "")),
                })
        has_trace = "position_trace" in f
        trace_samples = int(f["position_trace"]["t_s"].shape[0]) if has_trace and "t_s" in f["position_trace"] else 0
    return {
        "source": os.path.abspath(path),
        "total_frames": total,
        "origin_hits": hits,
        "appended_from_frame": int(appended_from) if appended_from is not None else None,
        "sessions": sessions,
        "has_position_trace": has_trace,
        "position_trace_samples": trace_samples,
        "applied": False,
        "hint": (
            "默认只预览。扫描可能多次经过原点，origin_hits 仅是候选；"
            "请核对后用 --boundaries（含首尾）或 --frames-per-scan 再运行。"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="按确认边界拆分被追加写坏的 scandata.h5")
    parser.add_argument("source")
    parser.add_argument("--out", default=None)
    parser.add_argument("--boundaries", default=None,
                        help="逗号分隔的帧号，含首尾，例如 0,5,9")
    parser.add_argument("--frames-per-scan", type=int, default=None,
                        help="每段会话的帧数（等长时）")
    parser.add_argument("--overwrite", action="store_true",
                        help="允许覆盖已存在的恢复副本（默认独占创建）")
    args = parser.parse_args()

    if args.boundaries is None and args.frames_per_scan is None:
        print(json.dumps(preview(args.source), ensure_ascii=False, indent=2))
        return 0

    with h5py.File(args.source, "r") as f:
        total = int(f["data"].shape[0])
    if args.boundaries:
        bounds = [int(v) for v in args.boundaries.split(",") if v.strip()]
    else:
        bounds = frames_per_scan(total, args.frames_per_scan)
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.source)),
                                   "recovered")
    report = split_file(args.source, out, bounds, total, overwrite=args.overwrite)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
