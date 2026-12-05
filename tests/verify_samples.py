"""校验 v1.4.0 的样例 H5：写盘保护、会话记录、追加与拆分。

用法（在 acquisition_app_v1.4.0 目录下）：
    python tests/verify_samples.py [samples 目录]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))


def attr(obj, key):
    if key not in obj.attrs:
        return None
    value = obj.attrs[key]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, np.ndarray):
        return value.item() if value.size == 1 else value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    return value


def sessions_of(f) -> list[dict]:
    out = []
    if "sessions" not in f:
        return out
    for name in sorted(f["sessions"].keys()):
        sub = f["sessions"][name]
        out.append({
            "name": name,
            "start": int(attr(sub, "start_frame")),
            "end": int(attr(sub, "end_frame")),
            "frames": int(attr(sub, "frames")),
            "status": attr(sub, "status"),
            "mode": attr(sub, "acquisition_mode"),
            "time_source": attr(sub, "frame_time_source"),
            "tiff_count": int(attr(sub, "tiff_count") or 0),
        })
    return out


UTC_RE = re.compile(r"T\d{2}:\d{2}:\d{2}\+00:00$")


def verify_scan_core(path: Path, label: str, mode: str, status: str) -> dict:
    with h5py.File(path, "r") as f:
        data = f["data"]
        frames = int(data.shape[0])
        check(f"{label}: /data 三维 uint16", data.ndim == 3 and data.dtype == np.uint16,
              f"{data.shape} {data.dtype}")
        check(f"{label}: 按帧分块 + 压缩",
              data.chunks == (1,) + data.shape[1:]
              and data.compression in ("gzip", "lzf")
              and bool(data.shuffle), str(data.chunks))
        check(f"{label}: /x、/y float64 长度=帧数",
              f["x"].dtype == np.float64 and f["x"].shape == (frames,)
              and f["y"].shape == (frames,))
        check(f"{label}: /frame_id 连续全局帧号",
              np.array_equal(f["frame_id"][:], np.arange(frames, dtype=np.int64)))
        times = f["frame_time_s"][:]
        check(f"{label}: /frame_time_s 长度=帧数", times.shape == (frames,))
        check(f"{label}: 帧时刻来源为 worker 读帧",
              attr(f, "frame_time_source") == "host_read",
              str(attr(f, "frame_time_source")))
        check(f"{label}: UTC 收尾时间带时区",
              UTC_RE.search(str(attr(f, "scan_finished_utc") or "") or "") is not None,
              str(attr(f, "scan_finished_utc")))
        check(f"{label}: 数组语义/单位", attr(f, "intensity_axes") == "frame,y,x"
              and attr(f, "position_unit") == "mm")
        check(f"{label}: 处理状态与 has_dark 一致",
              attr(f, "processing_state") in ("raw", "dark_subtracted_clipped")
              and bool(attr(f, "has_dark")) == (attr(f, "processing_state") ==
                                                "dark_subtracted_clipped"))
        check(f"{label}: 完成/中止标记", attr(f, "scan_status") == status
              and attr(f, "length_check") == "ok"
              and attr(f, "missing_nodes") == "none",
              f"status={attr(f,'scan_status')} len={attr(f,'length_check')} "
              f"missing={attr(f,'missing_nodes')}")
        check(f"{label}: frame_count 与 /data 一致",
              int(attr(f, "frame_count")) == frames)
        check(f"{label}: acquisition_mode", attr(f, "acquisition_mode") == mode,
              str(attr(f, "acquisition_mode")))
        check(f"{label}: 旧属性仍在", "acquisition" in f.attrs
              and "wavelength" in f.attrs and "detector_size" in f.attrs)
        return {"frames": frames, "times": times,
                "sessions": sessions_of(f),
                "status": attr(f, "scan_status")}


def verify_sessions(f, label: str, frames: int, expect_sessions: int,
                    expect_modes: list[str] | None = None) -> None:
    sessions = sessions_of(f)
    check(f"{label}: 会话数", len(sessions) == expect_sessions,
          f"{len(sessions)} != {expect_sessions}: {sessions}")
    if not sessions:
        return
    check(f"{label}: 会话区间连续且覆盖全部帧",
          sessions[0]["start"] == 0 and sessions[-1]["end"] == frames
          and all(a["end"] == b["start"] for a, b in zip(sessions, sessions[1:])),
          str([(s["start"], s["end"]) for s in sessions]))
    check(f"{label}: 每段 frames = end-start",
          all(s["frames"] == s["end"] - s["start"] for s in sessions))
    check(f"{label}: 会话总数属性",
          int(attr(f["sessions"], "count")) == len(sessions))
    for s in sessions:
        start = s["start"]
        if start < frames:
            check(f"{label}: 会话 {s['name']} 首帧位置为原点",
                  abs(float(f["x"][start])) < 1e-9 and abs(float(f["y"][start])) < 1e-9,
                  f"x={float(f['x'][start])} y={float(f['y'][start])}")
    if expect_modes:
        check(f"{label}: 会话模式", [s["mode"] for s in sessions] == expect_modes,
              str([s["mode"] for s in sessions]))


def verify_point_sessions_times(f, label: str) -> None:
    sessions = sessions_of(f)
    times = f["frame_time_s"][:]
    for s in sessions:
        seg = times[s["start"]:s["end"]]
        if s["time_source"] == "unknown":
            check(f"{label}: 旧会话 {s['name']} 时刻标为未知", np.all(np.isnan(seg)))
        else:
            check(f"{label}: 会话 {s['name']} 时刻有限且单调",
                  np.all(np.isfinite(seg)) and np.all(np.diff(seg) >= -1e-9))


def verify_manual(path: Path, label: str, expect_dark: bool) -> None:
    with h5py.File(path, "r") as f:
        data = f["data"]
        check(f"{label}: 单帧二维 uint16", data.ndim == 2 and data.dtype == np.uint16)
        check(f"{label}: 无 /x、/y、/frame_id 数据集",
              "x" not in f and "y" not in f and "frame_id" not in f)
        check(f"{label}: intensity_axes=y,x", attr(f, "intensity_axes") == "y,x")
        check(f"{label}: 处理状态正确",
              attr(f, "processing_state") ==
              ("dark_subtracted_clipped" if expect_dark else "raw")
              and bool(attr(f, "has_dark")) == expect_dark)
        check(f"{label}: 扣暗前 TIFF 保留",
              attr(f, "tiff_image_state") == "raw"
              and (path.parent / str(attr(f, "tiff_image_path"))).exists())
        check(f"{label}: 手动单帧没有 /sessions 扫描记录", "sessions" not in f)


def main() -> int:
    samples = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "samples"
    samples = samples.resolve()
    summary = json.loads((samples / "verification.json").read_text(encoding="utf-8"))

    # ---------------- Andor 读出模式 ----------------
    rate = summary["readout_rate_switch"]
    check("读出模式: 下拉包含 560/200 MHz",
          "560 MHz - fastest readout" in rate["rates"]
          and "200 MHz - lowest noise" in rate["rates"], str(rate["rates"]))
    check("读出模式: 560 MHz 切换成功且保持 16-bit",
          rate["mode560"] == "560 MHz - fastest readout"
          and rate["depth560"] == 16, str(rate))
    check("读出模式: 200 MHz 切回低噪声",
          rate["mode200"] == "200 MHz - lowest noise"
          and rate["depth200"] == 16, str(rate))
    check("读出模式: 写入 H5 camera_readout_mode/camera_readout_rate",
          rate["h5_mode"] == "200 MHz - lowest noise"
          and rate["h5_rate"] == "280 MHz", str(rate))

    # ---------------- 基本模式 ----------------
    core = verify_scan_core(samples / "point_dark_on_tiff_on" / "scandata.h5",
                            "逐点(扣暗+TIFF)", "point_scan", "completed")
    with h5py.File(samples / "point_dark_on_tiff_on" / "scandata.h5", "r") as f:
        verify_sessions(f, "逐点(扣暗+TIFF)", core["frames"], 1, ["point_scan"])
        verify_point_sessions_times(f, "逐点(扣暗+TIFF)")
        check("逐点(扣暗+TIFF): TIFF 全局帧号命名",
              sorted(p.name for p in (samples / "point_dark_on_tiff_on" / "raw_data").glob("scan_*.tif"))
              == [f"scan_{i:03d}.tif" for i in range(core["frames"])])
        check("逐点(扣暗+TIFF): 暗场按会话命名",
              (samples / "point_dark_on_tiff_on" / "raw_data" / "dark_session001.tif").exists()
              and (samples / "point_dark_on_tiff_on" / "raw_data" / "dark.tif").exists())

    verify_scan_core(samples / "point_reuse_dark_tiff_off" / "scandata.h5",
                     "逐点(复用暗场)", "point_scan", "completed")
    verify_scan_core(samples / "point_aborted" / "scandata.h5",
                     "逐点(中断)", "point_scan", "aborted")

    fly_missing = verify_scan_core(samples / "fly_trace_missing" / "scandata.h5",
                                   "飞扫(无轨迹)", "fly_scan", "completed")
    with h5py.File(samples / "fly_trace_missing" / "scandata.h5", "r") as f:
        check("飞扫(无轨迹): available=0 且有原因",
              int(attr(f, "fly_trace_available")) == 0 and bool(attr(f, "fly_trace_reason")))
        verify_sessions(f, "飞扫(无轨迹)", fly_missing["frames"], 1, ["fly_scan"])

    fly_ok = verify_scan_core(samples / "fly_trace_available" / "scandata.h5",
                              "飞扫(有轨迹)", "fly_scan", "completed")
    with h5py.File(samples / "fly_trace_available" / "scandata.h5", "r") as f:
        g = f["position_trace"]
        check("飞扫(有轨迹): frame_idx 为文件内帧号",
              attr(g, "frame_index_scope") == "file" and int(attr(g, "frame_index_base")) == 0)
        check("飞扫(有轨迹): 轨迹覆盖写盘帧",
              int(attr(f, "fly_trace_covers_frames")) == 1)

    verify_manual(samples / "manual_cmi_dark" / "scandata.h5", "手动CMI(扣暗)", True)
    verify_manual(samples / "manual_cmi_no_dark" / "scandata.h5", "手动CMI(未扣暗)", False)

    # ---------------- 旧文件追加 ----------------
    with h5py.File(samples / "legacy_append" / "scandata.h5", "r") as f:
        check("旧文件追加: 补齐 frame_id", np.array_equal(f["frame_id"][:], [0, 1]))
        check("旧文件追加: 旧帧时刻 NaN、新帧有限",
              np.isnan(f["frame_time_s"][0]) and np.isfinite(f["frame_time_s"][1]))
        check("旧文件追加: 旧帧记为 legacy_unknown",
              sessions_of(f)[0]["status"] == "legacy_unknown")
        verify_sessions(f, "旧文件追加", 2, 2)

    # ---------------- 覆写保护 ----------------
    cancel = summary["overwrite_cancel"]
    check("覆写取消: 不启动采集且旧文件不变",
          cancel["worker_started"] is False and cancel["frames_after"] == 5, str(cancel))

    locked = summary["backup_locked"]
    check("覆写被占用: 备份失败、不采集、旧数据完整",
          locked["worker_started"] is False and locked["frames_after"] == 5
          and locked["backup_dirs"] == [], str(locked))

    overwrite = summary["overwrite_ok"]
    check("覆写成功: 旧数据备份为 5 帧、新文件 4 帧",
          overwrite["backup_exists"] and overwrite["backup_frames"] == 5
          and overwrite["frames"] == 4, str(overwrite))
    with h5py.File(samples / "overwrite_ok" / "scandata.h5", "r") as f:
        verify_sessions(f, "覆写成功", 4, 1, ["point_scan"])
        check("覆写成功: 记录备份路径", bool(attr(f, "scan_backup_path")))

    # ---------------- 显式追加 ----------------
    appended = summary["append_explicit"]
    check("追加一次: 5+4=9 帧", appended["frames"] == 9, str(appended["frames"]))
    with h5py.File(samples / "append_explicit" / "scandata.h5", "r") as f:
        verify_sessions(f, "追加一次", 9, 2, ["unknown", "point_scan"])
        verify_point_sessions_times(f, "追加一次")
        check("追加一次: 追加标记", int(attr(f, "append_sessions")) == 1
              and int(attr(f, "appended_from_frame")) == 5)
        check("追加一次: 文件级帧号连续", np.array_equal(f["frame_id"][:], np.arange(9)))
        check("追加一次: 第二段 TIFF 用全局帧号",
              sorted(p.name for p in (samples / "append_explicit" / "raw_data").glob("scan_*.tif"))
              == [f"scan_{i:03d}.tif" for i in range(5, 9)])

    twice = summary["append_twice"]
    check("追加两次: 5+4+4=13 帧", twice["frames"] == 13, str(twice["frames"]))
    with h5py.File(samples / "append_twice" / "scandata.h5", "r") as f:
        verify_sessions(f, "追加两次", 13, 3, ["unknown", "point_scan", "point_scan"])
        verify_point_sessions_times(f, "追加两次")
        check("追加两次: 追加计数=2", int(attr(f, "append_sessions")) == 2)

    # ---------------- 飞扫追加 ----------------
    fly = summary["append_fly"]
    check("飞扫追加: 帧数为 5 + 实际飞扫帧", fly["frames"] > 5, str(fly["frames"]))
    with h5py.File(samples / "append_fly" / "scandata.h5", "r") as f:
        verify_sessions(f, "飞扫追加", int(f["data"].shape[0]), 2, ["unknown", "fly_scan"])
        g = f["position_trace"]
        idx = g["frame_idx"][:]
        valid = idx[idx >= 0]
        check("飞扫追加: 轨迹帧号从第二段起点开始",
              int(attr(g, "frame_index_base")) == 5 and valid.min() >= 5,
              f"base={attr(g,'frame_index_base')} min={valid.min() if valid.size else None}")
        check("飞扫追加: 会话记录轨迹基线",
              int(attr(f["sessions"]["session_001"], "trace_frame_base")) == 5)
        total = int(f["data"].shape[0])
        check("飞扫追加: 帧级轨迹数组按文件全长对齐",
              g["frame_time_s"].shape == (total,)
              and np.all(np.isnan(g["frame_time_s"][:5]))
              and np.all(np.isfinite(g["frame_time_s"][5:])),
              f"shape={g['frame_time_s'].shape}")

    conflict = summary["append_fly_conflict"]
    check("飞扫冲突: 已有轨迹时拒绝追加、旧文件不变",
          conflict["worker_started"] is False and conflict["frames"] == 5, str(conflict))

    mismatch = summary["append_roi_mismatch"]
    check("ROI 不一致: 写入前拒绝、旧文件不变",
          mismatch["worker_started"] is False and mismatch["frames"] == 5, str(mismatch))

    # ---------------- 写盘失败 / 节点缺失 / 目标抢占 ----------------
    appears = summary["target_appears"]
    check("目标文件抢占: 独占创建失败",
          appears["write_ok"] is False and appears["status"]["status"] == "write_failed",
          str(appears))
    check("目标文件抢占: 原文件字节未被收尾改写",
          appears["bytes_unchanged"] is True and appears["old_status"] == "completed",
          str(appears))
    with h5py.File(samples / "target_appears" / "scandata.h5", "r") as f:
        check("目标文件抢占: 旧文件帧数与状态不变",
              int(f["data"].shape[0]) == 1 and attr(f, "scan_status") == "completed")

    rollback = summary["partial_rollback"]
    check("半帧失败: 五个数组一起回滚",
          rollback["raised"] is True and rollback["lengths"] == [1, 1, 1, 1, 1],
          str(rollback))

    repair = summary["finalize_repair"]
    check("收尾修复: 截断到共同完整前缀",
          repair["lengths"] == [1, 1, 1, 1, 1] and repair["repaired"] is True
          and repair["status"]["frames"] == 1, str(repair))

    for name, label in (
        ("append_roi_offset", "ROI 偏移不同"),
        ("append_mapping", "坐标映射不同"),
        ("append_processing_state", "扣暗状态不同"),
        ("append_hw_roi", "硬件 ROI 偏移不同"),
        ("append_object_cal", "物面采样不同"),
    ):
        data = summary[name]
        check(f"{label}: 追加前拒绝", data["worker_started"] is False
              and data["frames"] == 5, str(data))

    swapped = summary["append_swapped"]
    check("追加目标被替换: 拒绝写入且不改替换文件",
          swapped["prepared"] is True and swapped["write_ok"] is False
          and swapped["bytes_unchanged"] is True
          and swapped["old_status"] == "completed"
          and swapped["marker"] == "replacement", str(swapped))

    middle = summary["write_failure_middle"]
    check("中间帧失败: 停止采集，H5 帧号连续",
          middle["frames"] == 2 and middle["ids"] == [0, 1]
          and middle["status"] == "write_failed", str(middle))
    check("中间帧失败: TIFF 与 H5 帧号一一对应",
          middle["tiffs"] == ["scan_000.tif", "scan_001.tif"]
          and middle["tiff_frame_count"] == 2, str(middle["tiffs"]))

    noidx = summary["split_trace_no_frame_idx"]
    check("拆分缺 frame_idx: 标不可用且不生成轨迹组",
          noidx["trace"]["copied"] is False and str(noidx["available"]) == "0"
          and str(noidx["samples"]) == "0" and noidx["has_group"] is False
          and "frame_idx" in str(noidx["reason"]), str(noidx))

    failed = summary["write_failure"]
    check("写盘失败: 只保留前 2 帧前缀", failed["frames"] == 2, str(failed["frames"]))
    with h5py.File(samples / "write_failure" / "scandata.h5", "r") as f:
        check("写盘失败: 状态 write_failed",
              attr(f, "scan_status") == "write_failed"
              and int(attr(f, "write_failures")) >= 1,
              f"{attr(f,'scan_status')} {attr(f,'write_failures')}")
        check("写盘失败: 错误信息记录真实写盘原因",
              "disk full" in str(attr(f, "scan_error")), str(attr(f, "scan_error")))
        check("写盘失败: 前缀帧号连续",
              np.array_equal(f["frame_id"][:], np.arange(2)))

    missing = summary["missing_node"]
    with h5py.File(samples / "missing_node" / "scandata.h5", "r") as f:
        check("节点缺失: 标 aborted 且记录缺失节点",
              attr(f, "scan_status") == "aborted"
              and attr(f, "missing_nodes") == "frame_id"
              and attr(f, "length_check") == "mismatch",
              f"{attr(f,'scan_status')} {attr(f,'missing_nodes')}")

    # ---------------- 帧时刻与写盘延迟解耦 ----------------
    delay = summary["frame_time_delay"]
    with h5py.File(samples / "frame_time_delay" / "scandata.h5", "r") as f:
        t = f["frame_time_s"][:]
        diffs = np.diff(t)
        check("写盘延迟: 帧间隔不受 0.25 s 写延迟影响",
              delay["frames"] == 4 and np.all(diffs > 0) and np.all(diffs < 0.12),
              f"diffs={np.round(diffs, 3).tolist()}")
        check("写盘延迟: 时刻来源 host_read", attr(f, "frame_time_source") == "host_read")

    # ---------------- 兼容性拒绝 / 附件被占用 ----------------
    manual2d = summary["append_manual_2d"]
    check("手动单帧文件: 追加前拒绝且不启动",
          manual2d["worker_started"] is False and manual2d["data_ndim"] == 2, str(manual2d))

    tiff = summary["tiff_locked"]
    check("TIFF 被占用: H5 仍完整写入", tiff["finished"] is True and tiff["frames"] == 4,
          str(tiff))
    with h5py.File(samples / "tiff_locked" / "scandata.h5", "r") as f:
        check("TIFF 被占用: 扫描状态 completed 且长度一致",
              attr(f, "scan_status") == "completed" and attr(f, "length_check") == "ok")

    # ---------------- 首帧后目标被替换/移走 ----------------
    new_repl = summary["replace_after_first_new"]
    check("首帧后替换(新建): 后续帧未写入替换文件",
          new_repl["frames"] == 5 and new_repl["marker"] == "replacement"
          and new_repl["status"] == "completed"
          and new_repl["sha_unchanged"] is True, str(new_repl))

    app_repl = summary["replace_after_first_append"]
    check("首帧后替换(追加): 替换文件保持 6 帧且字节不变",
          app_repl["frames"] == 6 and app_repl["marker"] == "replacement-append"
          and app_repl["status"] == "completed"
          and app_repl["sha_unchanged"] is True, str(app_repl))

    removed = summary["remove_after_first"]
    check("首帧后移走: 不新建残缺文件",
          removed["path_exists"] is False and removed["moved_frames"] == 1,
          str(removed))

    # ---------------- 身份检查与打开之间的竞态 ----------------
    swap = summary["race_precheck_swap"]
    check("预检后替换(同帧数/不同ROI): 替换件未被追加",
          swap["swapped"] is True and swap["frames"] == 5
          and swap["marker"] == "precheck-replacement"
          and swap["status"] == "completed"
          and swap["offset_x"] == 18.0
          and swap["sha_unchanged"] is True, str(swap))

    race_new = summary["race_handle_replace_new"]
    check("竞态(新建): 句柄身份识别替换，替换文件 5 帧不变",
          race_new["frames"] == 5 and race_new["marker"] == "race-replacement"
          and race_new["status"] == "completed"
          and race_new["sha_unchanged"] is True, str(race_new))

    race_app = summary["race_handle_replace_append"]
    check("竞态(追加): 句柄身份识别替换，替换文件 6 帧不变",
          race_app["frames"] == 6 and race_app["marker"] == "race-replacement-append"
          and race_app["status"] == "completed"
          and race_app["sha_unchanged"] is True, str(race_app))

    race_trace = summary["race_trace_replace"]
    check("竞态(轨迹): 替换文件未被写入轨迹",
          race_trace["sha_unchanged"] is True and race_trace["has_trace"] is False,
          str(race_trace))

    race_fin = summary["race_finalize_replace"]
    check("竞态(收尾): 替换文件字节与状态保持不变",
          race_fin["sha_unchanged"] is True and race_fin["marker"] == "finalize-replacement"
          and race_fin["status"] == "completed"
          and race_fin["result_status"] == "write_failed", str(race_fin))

    # ---------------- 二次拆分与覆盖状态 ----------------
    resplit = summary["resplit_copy_trace"]
    check("副本再拆分: 轨迹帧号跟随副本 frame_id",
          resplit["trace_idx"] == resplit["copy_ids"]
          and resplit["covers"] == 1
          and resplit["samples"] == len(resplit["copy_ids"]), str(resplit))
    check("副本再拆分: frame_id_offset 取首个真实帧号",
          resplit["offset"] == resplit["copy_ids"][0], str(resplit))

    partial = summary["split_coverage_partial"]
    check("部分帧有轨迹: 覆盖状态重算为 0",
          partial["available"] == 1 and partial["covers"] == 0
          and partial["frames_with_trace"] == 1, str(partial))
    check("部分帧有轨迹: frame_id_offset 取首个真实帧号",
          partial["offset"] == 5, str(partial))

    # ---------------- 拆分工具 ----------------
    recovered = samples / "append_explicit" / "recovered"
    for index, (start, end) in enumerate([(0, 5), (5, 9)], start=1):
        path = recovered / f"scandata_session{index}.h5"
        check(f"拆分: 第 {index} 段存在 {end - start} 帧",
              path.exists() and int(h5py.File(path, "r")["data"].shape[0]) == end - start)
    with h5py.File(samples / "append_explicit" / "scandata.h5", "r") as src, \
            h5py.File(recovered / "scandata_session2.h5", "r") as part:
        check("拆分: 第二段像素/位置/帧号与源一致",
              np.array_equal(part["data"][:], src["data"][5:9])
              and np.array_equal(part["x"][:], src["x"][5:9])
              and np.array_equal(part["frame_id"][:], src["frame_id"][5:9]))
        check("拆分: 副本重算长度状态", attr(part, "length_check") == "ok"
              and attr(part, "frame_id_offset") == 5)
    check("拆分: 报告标记 applied=true",
          json.loads((recovered / "split_report.json").read_text(encoding="utf-8"))
          ["applied"] is True)

    # 拆分飞扫样例：轨迹随副本复制、第二次独占创建失败
    fly_split = summary["split_fly"]
    check("拆分飞扫: 轨迹随副本复制",
          fly_split["trace"]["copied"] and fly_split["trace"]["samples"] > 0,
          str(fly_split))
    check("拆分飞扫: 第二次默认独占创建失败", fly_split["second_run_error"] == "exists")
    with h5py.File(samples / "split_fly" / "recovered" / "scandata_session1.h5", "r") as f:
        check("拆分飞扫: 副本轨迹可用且会话区间重算",
              attr(f, "fly_trace_available") == 1 and "position_trace" in f
              and int(attr(f, "fly_trace_samples")) > 0
              and int(attr(f["sessions"]["session_000"], "start_frame")) == 0)

    # 无法由读取端逐会话解释的参数，随会话保存
    with h5py.File(samples / "point_dark_on_tiff_on" / "scandata.h5", "r") as f:
        s = f["sessions"]["session_000"]
        check("会话记录 ROI/映射/标定/扣暗状态",
              int(attr(s, "roi_w")) == 96 and int(attr(s, "roi_h")) == 64
              and attr(s, "position_axis_mapping") == "swap_xy=0,invert_x=0,invert_y=0"
              and attr(s, "processing_state") == "dark_subtracted_clipped"
              and float(attr(s, "camera_pixel_size_um")) > 0)
        check("会话记录本段台面绝对原点",
              attr(s, "stage_origin_x_mm") is not None
              and attr(s, "stage_origin_y_mm") is not None)

    failed_items = [r for r in RESULTS if not r[1]]
    for name, ok, detail in RESULTS:
        print(("[PASS] " if ok else "[FAIL] ") + name
              + (f"  ({detail})" if detail and not ok else ""))
    print()
    if failed_items:
        print(f"VERIFY FAIL（{len(failed_items)}/{len(RESULTS)} 项）")
        return 1
    print(f"VERIFY PASS（{len(RESULTS)} 项全部通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
