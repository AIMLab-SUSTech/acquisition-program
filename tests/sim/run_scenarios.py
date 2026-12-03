"""用离线夹具跑采集模式与写盘保护场景，产出样例 H5 和字段快照。

不接触真实硬件：相机/位移台由 tests/sim/fake_devices.py 提供，
界面用 Qt 离屏后端，弹窗按场景自动应答。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import h5py  # noqa: E402
import numpy as np  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import main  # noqa: E402
from fake_devices import FakeCamera, FakeMotion  # noqa: E402

# ---------------------------------------------------------------- 弹窗应答
_ANSWERS = {
    "dark": True,            # 暗场对话框：Yes=采集，No=复用
    "target": "overwrite",   # 写入方式：overwrite / append / cancel
    "critical": [],          # 依次消耗
}


def _install_dialog_patches() -> None:
    QMessageBox.exec = lambda self: (
        QMessageBox.StandardButton.Yes
        if _ANSWERS["dark"]
        else QMessageBox.StandardButton.No
    )

    def _question(*args, **kwargs):
        text = " ".join(str(a) for a in args[1:4])
        if "确认写入方式" in text or "已有采集数据" in text:
            return {
                "overwrite": QMessageBox.StandardButton.Yes,
                "append": QMessageBox.StandardButton.No,
                "cancel": QMessageBox.StandardButton.Cancel,
            }[_ANSWERS["target"]]
        return QMessageBox.StandardButton.Yes

    QMessageBox.question = staticmethod(_question)
    QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    QMessageBox.information = staticmethod(lambda *a, **k: None)

    def _critical(*args, **kwargs):
        if _ANSWERS["critical"]:
            return _ANSWERS["critical"].pop(0)
        return QMessageBox.StandardButton.Cancel

    QMessageBox.critical = staticmethod(_critical)


def _install_preview_patches() -> None:
    def preview_stub(self):
        from Scanner import Scanner

        mode = {"矩形": "rectangle", "圆形": "round", "螺旋": "fermat"}.get(
            self.combo_scan_mode.currentText(), "rectangle"
        )
        self.scanner = Scanner(
            step=float(self.scan_step.text()),
            scan_range_x=float(self.scan_range_x.text()),
            scan_range_y=float(self.scan_range_y.text()),
            mode=mode,
        )
        self.scan_points.setText(str(len(self.scanner.x)))

    main.LogicWindow.preview_scan_path = preview_stub
    main.LogicWindow._draw_fly_preview = lambda self, *a, **k: None
    main.LogicWindow._save_fly_preview_image = lambda self, *a, **k: None
    main.LogicWindow._show_fly_preview_large = lambda self, *a, **k: None


# ------------------------------------------------------- 位置轨迹桩（互斥）
class _UnavailableTrace:
    def __init__(self, *args, **kwargs):
        self.reason = "simulated: XPS gathering unavailable"
        self.source = "none"

    def start(self) -> bool:
        return False

    def mark_frame(self, *args, **kwargs) -> None:
        return None

    def stop(self) -> dict:
        empty = np.empty(0, dtype=np.float64)
        return {
            "t_s": empty, "x_mm": empty, "y_mm": empty,
            "x_cmd_mm": empty, "y_cmd_mm": empty,
            "frame_time_s": empty, "frame_exposure_s": empty, "t_detect_s": empty,
            "stage_x_mm": empty, "stage_y_mm": empty,
            "raw_x_mm": empty, "raw_y_mm": empty, "raw_dev_um": empty,
            "L_um": empty,
            "exposure": np.empty(0, dtype=np.uint8),
            "frame_idx": np.empty(0, dtype=np.int32),
            "attrs": {
                "available": False, "reason": self.reason, "source": "none",
                "rate_hz": 0.0, "n_samples": 0, "frame_time_src": "none",
                "frame_pos_source": "unavailable",
            },
        }


class _AvailableTrace:
    def __init__(self, *args, **kwargs):
        self.reason = ""
        self._frames: list[float] = []

    def start(self) -> bool:
        return True

    def mark_frame(self, mono_time, exposure_s, **kwargs) -> None:
        self._frames.append(float(mono_time))

    def stop(self) -> dict:
        n = len(self._frames)
        m = max(50, n * 3)
        t = np.linspace(0.0, max(0.1, n * 0.01), m)
        x = 0.05 * np.sin(20 * t)
        y = 0.002 * np.arange(m) / max(1, m - 1)
        frame_t = (
            np.asarray(self._frames, dtype=np.float64) - self._frames[0]
            if self._frames else np.empty(0)
        )
        frame_idx = np.full(m, -1, dtype=np.int32)
        for i in range(min(n, m)):
            frame_idx[i] = i
        exposure = (np.arange(m) % 6 == 0).astype(np.uint8)
        L = np.gradient(x, t) * 0.002 * 1e6
        return {
            "t_s": t, "x_mm": x, "y_mm": y,
            "x_cmd_mm": x + 1e-5, "y_cmd_mm": y + 1e-5,
            "frame_time_s": frame_t,
            "frame_exposure_s": np.full(n, 0.002),
            "t_detect_s": frame_t,
            "stage_x_mm": x[:n] if n else np.empty(0),
            "stage_y_mm": y[:n] if n else np.empty(0),
            "raw_x_mm": x, "raw_y_mm": y,
            "raw_dev_um": np.abs(x - (x + 1e-5)) * 1000.0,
            "L_um": np.abs(L),
            "exposure": exposure,
            "frame_idx": frame_idx,
            "attrs": {
                "available": True, "source": "xps_gathering",
                "controller": "NewportXPS", "firmware": "SIM",
                "t0_epoch": time.time(), "n_samples": int(m), "rate_hz": 2000.0,
                "window_source": "host_clock", "camera_ttl": False,
                "frame_time_src": "sdk_metadata", "timestamp_ref": "simulated",
                "frame_pos_source": "trace_interp", "clock_offset_s": 0.0,
                "divisor": 5, "truncated": False, "fly_axis": 0,
                "pixel_size_mm": 0.0065,
                "median_window_L_um": 12.5, "median_window_L_cruise_um": 12.5,
                "median_window_L_all_um": 13.0,
                "L_definition": "slope_fit_times_exposure",
                "median_window_spacing_mm": 0.1,
                "spacing_cruise_measured_mm": 0.1,
                "spacing_all_measured_mm": 0.1,
                "median_window_speed_mm_s": 2.5,
                "frame_period_median_s": 0.04,
                "raw_pos_median_um": 0.5, "raw_pos_p95_um": 1.2,
                "window_note": "window = [frame_time - exposure, frame_time]",
            },
        }


# --------------------------------------------------------------- 运行辅助
def pump(app: QApplication, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def wait_until(app: QApplication, predicate, timeout: float = 90.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return False


def new_window(out_dir: Path, tiff_on: bool = True, camera_kwargs=None):
    win = main.LogicWindow()
    win.camera = FakeCamera(**(camera_kwargs or {}))
    win.motion = FakeMotion()
    win.bit_depth = win.camera.bit_depth
    win.save_dir_edit.setText(str(out_dir))
    win.default_save_dir = ""
    win.roi_w.setText("96")
    win.roi_h.setText("64")
    win.off_x.setText("0")
    win.off_y.setText("0")
    win.scan_range_x.setText("0.2")
    win.scan_range_y.setText("0.2")
    win.scan_step.setText("0.1")
    win.combo_scan_mode.setCurrentText("矩形")
    win.exposure_spin.setValue(1.0)
    win.chk_save_raw_frames.setChecked(tiff_on)
    return win


def configure_fly(win, axis="X", speed=2.5, exposure_ms=2.0):
    win.combo_fly_axis.setCurrentText(axis)
    win.fly_range_x.setText("0.1")
    win.fly_range_y.setText("0.1")
    win.fly_step.setText("0.1")
    win.spin_fly_speed.setValue(speed)
    win.spin_fly_exposure.setValue(exposure_ms)
    win.spin_fly_pixel.setValue(6.5)
    win._update_fly_calc()
    win._update_fly_plan()


def scan_finished(win) -> bool:
    return win.btn_cap.isEnabled() and not win.scan_in_progress


def read_attrs(path: Path) -> dict:
    out = {"datasets": {}, "attrs": {}, "groups": {}}
    with h5py.File(path, "r") as f:
        for name, obj in f.items():
            if isinstance(obj, h5py.Dataset):
                out["datasets"][name] = {
                    "shape": list(obj.shape),
                    "dtype": obj.dtype.name,
                    "chunks": list(obj.chunks) if obj.chunks else None,
                    "compression": obj.compression,
                    "shuffle": bool(obj.shuffle),
                }
            elif isinstance(obj, h5py.Group):
                out["groups"][name] = {
                    "datasets": {
                        k: list(v.shape) for k, v in obj.items()
                        if isinstance(v, h5py.Dataset)
                    },
                    "attrs": {k: _decode(obj.attrs[k]) for k in obj.attrs},
                }
        for key in f.attrs:
            out["attrs"][key] = _decode(f.attrs[key])
    return out


def _decode(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    return value


def session_summary(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with h5py.File(path, "r") as f:
        if "sessions" not in f:
            return []
        out = []
        for name in sorted(f["sessions"].keys()):
            sub = f["sessions"][name]
            out.append({
                "name": name,
                "start": int(sub.attrs.get("start_frame", -1)),
                "end": int(sub.attrs.get("end_frame", -1)),
                "frames": int(sub.attrs.get("frames", 0)),
                "status": _decode(sub.attrs.get("status", "")),
                "mode": _decode(sub.attrs.get("acquisition_mode", "")),
                "tiff_count": int(sub.attrs.get("tiff_count", 0)),
                "trace_available": bool(sub.attrs.get("trace_available", False)),
                "frame_time_source": _decode(sub.attrs.get("frame_time_source", "")),
            })
        return out


def frame_count(path: Path) -> int:
    if not path.exists():
        return -1
    with h5py.File(path, "r") as f:
        return int(f["data"].shape[0]) if "data" in f else -1


def _write_old_scan(out_dir: Path, frames: int = 5, with_trace: bool = False,
                    attrs: dict | None = None) -> Path:
    """造一个“上一次扫描”的 H5，模拟旧版本写出的文件。"""
    path = out_dir / "scandata.h5"
    out_dir.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        f.create_dataset(
            "data", data=np.zeros((frames, 64, 96), dtype=np.uint16),
            maxshape=(None, 64, 96), chunks=(1, 64, 96),
            compression="gzip", shuffle=True,
        )
        f.create_dataset("x", data=np.zeros(frames), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(frames), maxshape=(None,), chunks=(1,))
        f.attrs["acquisition"] = "逐点扫描"
        f.attrs["timestamp"] = "2026-11-30T10:00:00"
        f.attrs["scan_status"] = "completed"
        if attrs:
            for key, value in attrs.items():
                f.attrs[key] = value
        if with_trace:
            g = f.create_group("position_trace")
            g.create_dataset("t_s", data=np.linspace(0, 1, 10))
            g.create_dataset("frame_idx", data=np.zeros(10, dtype=np.int32))
    return path


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_point(app, out_dir: Path, tiff_on=True, camera_kwargs=None) -> dict:
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=tiff_on, camera_kwargs=camera_kwargs)
    planned = len(win.scanner.x) if hasattr(win, "scanner") else 0
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    result = {"finished": ok, "h5": str(out_dir / "scandata.h5"), "points": planned}
    win.close()
    app.processEvents()
    return result


def _run_fly(app, out_dir: Path, trace_cls, tiff_on=True) -> dict:
    original = main.PositionTraceRecorder
    main.PositionTraceRecorder = trace_cls
    try:
        _ANSWERS["dark"] = False
        win = new_window(out_dir, tiff_on=tiff_on,
                         camera_kwargs={"frame_interval_s": 0.006})
        win.dark_frame = np.full((64, 96), 500, dtype=np.uint16)
        configure_fly(win)
        planned = win._fly_planned_total
        win.start_fly_scan()
        ok = wait_until(app, lambda: scan_finished(win), 120)
        result = {"finished": ok, "h5": str(out_dir / "scandata.h5"),
                  "planned_frames": planned}
        win.close()
        app.processEvents()
        return result
    finally:
        main.PositionTraceRecorder = original


# ------------------------------------------------------------------ 场景
def scenario_point_dark_on_tiff_on(app, out_dir: Path) -> dict:
    return run_point(app, out_dir, tiff_on=True)


def scenario_point_reuse_dark_tiff_off(app, out_dir: Path) -> dict:
    _ANSWERS["dark"] = False
    win = new_window(out_dir, tiff_on=False)
    win.dark_frame = np.full((64, 96), 500, dtype=np.uint16)
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    result = {"finished": ok, "h5": str(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_point_aborted(app, out_dir: Path) -> dict:
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=True, camera_kwargs={"frame_interval_s": 0.05})
    win.start_scan()
    pump(app, 0.12)
    if win.worker is not None:
        win.worker.stop()
    ok = wait_until(app, lambda: scan_finished(win), 60)
    result = {"finished": ok, "h5": str(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_fly_trace_missing(app, out_dir: Path) -> dict:
    return _run_fly(app, out_dir, _UnavailableTrace)


def scenario_fly_trace_available(app, out_dir: Path) -> dict:
    return _run_fly(app, out_dir, _AvailableTrace, tiff_on=False)


def scenario_manual_dark(app, out_dir: Path) -> dict:
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=True)
    win.on_manual_save()
    pump(app, 0.2)
    result = {"h5": str(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_manual_no_dark(app, out_dir: Path) -> dict:
    _ANSWERS["dark"] = False
    win = new_window(out_dir, tiff_on=True)
    win.cmi_dark = None
    win.on_manual_save()
    pump(app, 0.2)
    result = {"h5": str(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_legacy_append(app, out_dir: Path) -> dict:
    """追加到旧版文件（只有 /data /x /y，没有 frame_id）。"""
    win = new_window(out_dir, tiff_on=False)
    path = _write_old_scan(out_dir, frames=1)
    win.save_dir = str(out_dir)
    win.current_scan_h5_name = "scandata.h5"
    win._session_mode = "append"
    win._scan_new_file = False
    win._session_frame_start = 1
    win._session_index = 0
    win._scan_started_utc = win._utc_now()
    win._scan_t0_mono = time.perf_counter()
    win._scan_is_fly = False
    win.pos_ref = True
    win._append_target_key = win._file_key(path)
    ok = win._write_scan_to_h5(
        np.full((64, 96), 100, dtype=np.uint16), 0.0, 0.0, h5_path=str(path)
    )
    result = {"write_ok": ok, "h5": str(path)}
    result["status"] = win._finalize_scan_h5(True, "legacy append")
    win.close()
    app.processEvents()
    return result


def scenario_overwrite_cancel(app, out_dir: Path) -> dict:
    """已有数据，用户在写入方式对话框点“取消”：不写任何东西。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "cancel"
    win = new_window(out_dir)
    win.start_scan()
    pump(app, 0.2)
    result = {
        "worker_started": getattr(win, "worker", None) is not None,
        "frames_after": frame_count(out_dir / "scandata.h5"),
    }
    win.close()
    app.processEvents()
    return result


def scenario_backup_locked(app, out_dir: Path) -> dict:
    """覆写时旧 scandata.h5 被占用：备份失败 → 不采集，旧数据保留。"""
    path = _write_old_scan(out_dir, frames=5)
    holder = open(path, "r+b")
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "overwrite"
    _ANSWERS["critical"] = []
    try:
        win = new_window(out_dir)
        win.start_scan()
        pump(app, 0.3)
        result = {
            "worker_started": getattr(win, "worker", None) is not None,
            "frames_after": frame_count(path),
            "backup_dirs": [p.name for p in out_dir.parent.iterdir()
                            if p.name.startswith(out_dir.name + "__backup")],
        }
        win.close()
        app.processEvents()
    finally:
        holder.close()
    return result


def scenario_overwrite_ok(app, out_dir: Path) -> dict:
    """覆写 = 旧目录改名备份 + 新建文件。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "overwrite"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    backups = [p for p in out_dir.parent.iterdir()
               if p.name.startswith(out_dir.name + "__backup")]
    result = {
        "finished": ok,
        "h5": str(out_dir / "scandata.h5"),
        "frames": frame_count(out_dir / "scandata.h5"),
        "backup_exists": bool(backups),
        "backup_frames": frame_count(backups[0] / "scandata.h5") if backups else -1,
        "sessions": session_summary(out_dir / "scandata.h5"),
    }
    win.close()
    app.processEvents()
    return result


def scenario_append_explicit(app, out_dir: Path) -> dict:
    """明确追加一次：5 帧旧数据 + 本次扫描。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    path = out_dir / "scandata.h5"
    result = {
        "finished": ok, "h5": str(path), "frames": frame_count(path),
        "sessions": session_summary(path), "points": len(win.scanner.x),
    }
    win.close()
    app.processEvents()
    return result


def scenario_append_twice(app, out_dir: Path) -> dict:
    """连续两次明确追加：三次会话的区间、帧号与原点。"""
    _write_old_scan(out_dir, frames=5)
    path = out_dir / "scandata.h5"
    results = []
    for _ in range(2):
        _ANSWERS["dark"] = True
        _ANSWERS["target"] = "append"
        _ANSWERS["critical"] = []
        win = new_window(out_dir)
        win.start_scan()
        ok = wait_until(app, lambda: scan_finished(win), 90)
        results.append({"finished": ok, "frames": frame_count(path),
                        "points": len(win.scanner.x)})
        win.close()
        app.processEvents()
    return {"h5": str(path), "runs": results, "frames": frame_count(path),
            "sessions": session_summary(path)}


def scenario_append_fly(app, out_dir: Path) -> dict:
    """逐点文件后追加飞扫：轨迹按文件帧号偏移。"""
    _write_old_scan(out_dir, frames=5)
    original = main.PositionTraceRecorder
    main.PositionTraceRecorder = _AvailableTrace
    try:
        _ANSWERS["dark"] = False
        _ANSWERS["target"] = "append"
        _ANSWERS["critical"] = []
        win = new_window(out_dir, tiff_on=False,
                         camera_kwargs={"frame_interval_s": 0.006})
        win.dark_frame = np.full((64, 96), 500, dtype=np.uint16)
        configure_fly(win)
        win.start_fly_scan()
        ok = wait_until(app, lambda: scan_finished(win), 120)
        path = out_dir / "scandata.h5"
        result = {"finished": ok, "h5": str(path), "frames": frame_count(path),
                  "sessions": session_summary(path)}
        win.close()
        app.processEvents()
        return result
    finally:
        main.PositionTraceRecorder = original


def scenario_append_fly_conflict(app, out_dir: Path) -> dict:
    """文件已有飞扫轨迹时拒绝追加飞扫（避免覆盖历史轨迹）。"""
    _write_old_scan(out_dir, frames=5, with_trace=True)
    original = main.PositionTraceRecorder
    main.PositionTraceRecorder = _AvailableTrace
    try:
        _ANSWERS["dark"] = False
        _ANSWERS["target"] = "append"
        _ANSWERS["critical"] = []
        win = new_window(out_dir, tiff_on=False,
                         camera_kwargs={"frame_interval_s": 0.006})
        win.dark_frame = np.full((64, 96), 500, dtype=np.uint16)
        configure_fly(win)
        win.start_fly_scan()
        pump(app, 0.3)
        result = {"worker_started": getattr(win, "worker", None) is not None,
                  "frames": frame_count(out_dir / "scandata.h5")}
        win.close()
        app.processEvents()
        return result
    finally:
        main.PositionTraceRecorder = original


def scenario_append_roi_mismatch(app, out_dir: Path) -> dict:
    """ROI 与既有文件不一致：写入前拒绝。"""
    _write_old_scan(out_dir, frames=5)  # 64×96
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.roi_w.setText("48")
    win.roi_h.setText("32")
    win.start_scan()
    pump(app, 0.3)
    result = {"worker_started": getattr(win, "worker", None) is not None,
              "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_target_appears(app, out_dir: Path) -> dict:
    """新建模式首次写盘时目标文件已出现：独占失败，且收尾不得改写别人的文件。"""
    path = out_dir / "scandata.h5"
    win = new_window(out_dir)
    win.save_dir = str(out_dir)
    win.current_scan_h5_name = "scandata.h5"
    win._session_mode = "new"
    win._scan_new_file = True
    win._session_frame_start = 0
    win._session_index = 0
    win._scan_started_utc = win._utc_now()
    win._scan_t0_mono = time.perf_counter()
    win._scan_frames_written = 0
    win.pos_ref = True
    _write_old_scan(out_dir, frames=1)  # 启动检查之后才出现
    before = _sha256(path)
    ok = win._write_scan_to_h5(np.zeros((64, 96), np.uint16), 0.0, 0.0)
    status = win._finalize_scan_h5(True, "target appears")
    after = _sha256(path)
    with h5py.File(path, "r") as f:
        old_status = f.attrs.get("scan_status")
    result = {"write_ok": ok, "status": status, "frames": frame_count(path),
              "bytes_unchanged": before == after, "old_status": old_status}
    win.close()
    app.processEvents()
    return result


def scenario_partial_rollback(app, out_dir: Path) -> dict:
    """写 /y 失败时，_append_frame 必须把 /data、/x 一起回滚。"""
    path = out_dir / "scandata.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((1, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(1), maxshape=(None,), chunks=(1,))
        # /y 不可扩展：写第二帧时 resize 失败，模拟写到一半失败
        f.create_dataset("y", data=np.zeros(1), maxshape=(1,), chunks=(1,))
        f.create_dataset("frame_id", data=np.zeros(1, np.int64),
                         maxshape=(None,), dtype=np.int64, chunks=(1,))
        f.create_dataset("frame_time_s", data=np.zeros(1),
                         maxshape=(None,), chunks=(1,))
    raised = ""
    with h5py.File(path, "a") as f:
        try:
            main.LogicWindow._append_frame(
                f, np.ones((64, 96), np.uint16),
                np.array([0.1]), np.array([0.1]), 0.5,
            )
        except Exception as exc:  # noqa: BLE001
            raised = str(exc)
        lengths = [int(f[k].shape[0]) for k in
                   ("data", "x", "y", "frame_id", "frame_time_s")]
    result = {"raised": bool(raised), "lengths": lengths}
    app.processEvents()
    return result


def scenario_finalize_repair(app, out_dir: Path) -> dict:
    """收尾时数组长度不一致：截断到共同完整前缀并标记 repaired。"""
    path = out_dir / "scandata.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((2, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(2), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(1), maxshape=(None,), chunks=(1,))
        f.create_dataset("frame_id", data=np.zeros(1, np.int64),
                         maxshape=(None,), dtype=np.int64, chunks=(1,))
        f.create_dataset("frame_time_s", data=np.zeros(1),
                         maxshape=(None,), chunks=(1,))
        f.attrs["scan_status"] = "in_progress"
    win = new_window(out_dir)
    win.save_dir = str(out_dir)
    win.current_scan_h5_name = "scandata.h5"
    win._session_owns_file = True
    win._owned_file_key = win._file_key(path)
    win._h5_write_failures = 1
    win._h5_write_error = "simulated partial write"
    win._scan_t0_mono = time.perf_counter()
    status = win._finalize_scan_h5(True, "repair")
    with h5py.File(path, "r") as f:
        lengths = [int(f[k].shape[0]) for k in
                   ("data", "x", "y", "frame_id", "frame_time_s")]
        repaired = bool(f.attrs.get("repaired_prefix", False))
    result = {"status": status, "lengths": lengths, "repaired": repaired}
    win.close()
    app.processEvents()
    return result


def _run_refused_append(app, out_dir: Path, attrs: dict) -> dict:
    """带不兼容属性的旧文件 + 追加：应在启动前拒绝。"""
    _write_old_scan(out_dir, frames=5, attrs=attrs)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.start_scan()
    pump(app, 0.3)
    result = {"worker_started": getattr(win, "worker", None) is not None,
              "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_append_roi_offset(app, out_dir: Path) -> dict:
    """ROI 宽高相同、偏移不同：拒绝追加。"""
    return _run_refused_append(out_dir=out_dir, app=app, attrs={
        "offset_x": np.array([18.0]), "offset_y": np.array([40.0]),
    })


def scenario_append_mapping(app, out_dir: Path) -> dict:
    """坐标映射不同：拒绝追加。"""
    return _run_refused_append(out_dir=out_dir, app=app, attrs={
        "position_axis_mapping": "swap_xy=0,invert_x=1,invert_y=0",
    })


def scenario_append_processing_state(app, out_dir: Path) -> dict:
    """扣暗状态不同：拒绝追加。"""
    return _run_refused_append(out_dir=out_dir, app=app, attrs={
        "processing_state": "raw", "has_dark": np.bool_(False),
    })


def scenario_append_hw_roi(app, out_dir: Path) -> dict:
    """软件裁剪相同、硬件 ROI 偏移不同：拒绝追加。"""
    _write_old_scan(out_dir, frames=5, attrs={
        "hw_roi_size": np.array([96, 64]),
        "hw_roi_offset": np.array([96, 40]),
        "sw_crop_offset": np.array([0, 0]),
        "roi_steps": np.array([8, 2]),
    })
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win._hw_roi_info = {
        "width": 96, "height": 64, "x0": 192, "y0": 40,
        "sw_off_x": 0, "sw_off_y": 0, "step_x": 8, "step_y": 2,
    }
    win.start_scan()
    pump(app, 0.3)
    result = {"worker_started": getattr(win, "worker", None) is not None,
              "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_append_object_cal(app, out_dir: Path) -> dict:
    """物面采样不同：拒绝追加。"""
    _write_old_scan(out_dir, frames=5, attrs={
        "object_pixel_size_um": np.float64(2.76),
    })
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.edit_object_pixel.setText("3.12")
    win.start_scan()
    pump(app, 0.3)
    result = {"worker_started": getattr(win, "worker", None) is not None,
              "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_append_swapped(app, out_dir: Path) -> dict:
    """追加校验通过后目标被换成另一份文件：拒绝写入且不改写替换文件。"""
    path = _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.save_dir = str(out_dir)
    prepared = win._prepare_scan_target(False)
    win.current_scan_h5_name = "scandata.h5"
    # 校验通过后换成另一份 6 帧文件（新的 inode）
    os.remove(path)
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((6, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(6), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(6), maxshape=(None,), chunks=(1,))
        f.attrs["scan_status"] = "completed"
        f.attrs["marker"] = "replacement"
    before = _sha256(path)
    win._scan_t0_mono = time.perf_counter()
    win._scan_frames_written = 0
    win.pos_ref = True
    write_ok = win._write_scan_to_h5(np.zeros((64, 96), np.uint16), 0.0, 0.0)
    status = win._finalize_scan_h5(True, "swapped")
    after = _sha256(path)
    with h5py.File(path, "r") as f:
        old_status = f.attrs.get("scan_status")
        marker = f.attrs.get("marker")
    result = {"prepared": bool(prepared), "write_ok": write_ok, "status": status,
              "bytes_unchanged": before == after, "old_status": old_status,
              "marker": marker, "frames": frame_count(path)}
    win.close()
    app.processEvents()
    return result


def scenario_write_failure_middle(app, out_dir: Path) -> dict:
    """中间一帧失败后停止采集：H5 前缀、帧号与 TIFF 必须一一对应。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=True,
                     camera_kwargs={"frame_interval_s": 0.02})
    original = win._write_scan_to_h5
    state = {"calls": 0}

    def flaky(img, x, y, **kwargs):
        state["calls"] += 1
        if state["calls"] >= 3:
            win._record_write_failure("simulated middle frame failure")
            return False
        return original(img, x, y, **kwargs)

    win._write_scan_to_h5 = flaky
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    path = out_dir / "scandata.h5"
    with h5py.File(path, "r") as f:
        ids = f["frame_id"][:].tolist()
        status = f.attrs.get("scan_status")
        frames = int(f["data"].shape[0])
    tiffs = sorted(p.name for p in (out_dir / "raw_data").glob("scan_*.tif"))
    result = {"finished": ok, "frames": frames, "ids": ids, "tiffs": tiffs,
              "status": status, "tiff_frame_count": win._tiff_frame_count}
    win.close()
    app.processEvents()
    return result


def scenario_split_trace_no_frame_idx(app, out_dir: Path) -> dict:
    """源轨迹缺 frame_idx：拆分副本必须标不可用，不能输出空但“可用”的轨迹。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "split_tool2", ROOT / "app" / "tools" / "split_appended_scan.py"
    )
    split_tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(split_tool)
    path = out_dir / "scandata.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((4, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(4), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(4), maxshape=(None,), chunks=(1,))
        g = f.create_group("position_trace")
        g.create_dataset("t_s", data=np.linspace(0.0, 0.1, 5))
        g.attrs["available"] = True
        g.attrs["n_samples"] = 5
        f.attrs["fly_trace_available"] = 1
        f.attrs["fly_trace_samples"] = 5
    report = split_tool.split_file(
        str(path), str(out_dir / "recovered"), [0, 4], 4
    )
    copy = out_dir / "recovered" / "scandata_session1.h5"
    with h5py.File(copy, "r") as f:
        result = {
            "trace": report["sessions"][0]["trace"],
            "available": f.attrs.get("fly_trace_available"),
            "samples": f.attrs.get("fly_trace_samples"),
            "reason": f.attrs.get("fly_trace_reason"),
            "has_group": "position_trace" in f,
        }
    return result


def _write_marker_h5(path: Path, frames: int, marker: str) -> None:
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((frames, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(frames), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(frames), maxshape=(None,), chunks=(1,))
        f.attrs["scan_status"] = "completed"
        f.attrs["marker"] = marker


def _inject_after_first(win, action):
    """在首帧成功提交后执行一次 action(path)，模拟目标被替换/移走。"""
    original = win._write_scan_to_h5
    state = {"done": False}

    def wrapper(img, x, y, **kwargs):
        ok = original(img, x, y, **kwargs)
        if ok and not state["done"]:
            state["done"] = True
            action()
        return ok

    win._write_scan_to_h5 = wrapper


def scenario_replace_after_first_new(app, out_dir: Path) -> dict:
    """新建模式：首帧成功后目标被替换，后续帧不得写入替换文件。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    state = {"sha": ""}

    def action():
        os.remove(path)
        _write_marker_h5(path, 5, "replacement")
        state["sha"] = _sha256(path)

    _inject_after_first(win, action)
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    with h5py.File(path, "r") as f:
        frames = int(f["data"].shape[0])
        marker = f.attrs.get("marker")
        status = f.attrs.get("scan_status")
    result = {"finished": ok, "frames": frames, "marker": marker,
              "status": status, "sha_unchanged": _sha256(path) == state["sha"]}
    win.close()
    app.processEvents()
    return result


def scenario_replace_after_first_append(app, out_dir: Path) -> dict:
    """追加模式：首帧成功后目标被替换，后续帧不得写入替换文件。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    state = {"sha": ""}

    def action():
        os.remove(path)
        _write_marker_h5(path, 6, "replacement-append")
        state["sha"] = _sha256(path)

    _inject_after_first(win, action)
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    with h5py.File(path, "r") as f:
        frames = int(f["data"].shape[0])
        marker = f.attrs.get("marker")
        status = f.attrs.get("scan_status")
    result = {"finished": ok, "frames": frames, "marker": marker,
              "status": status, "sha_unchanged": _sha256(path) == state["sha"]}
    win.close()
    app.processEvents()
    return result


def scenario_remove_after_first(app, out_dir: Path) -> dict:
    """新建模式：首帧成功后目标被移走，后续帧不得新建残缺文件。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    moved = out_dir / "moved.h5"

    _inject_after_first(win, lambda: os.replace(path, moved))
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    result = {
        "finished": ok,
        "path_exists": path.exists(),
        "moved_frames": frame_count(moved) if moved.exists() else -1,
    }
    win.close()
    app.processEvents()
    return result


def _race_replace(win, path: Path, frames: int, marker: str, state: dict) -> None:
    """模拟“身份检查之后、打开之前”被替换：连路径检查也伪装成旧文件。"""
    stale = win._owned_file_key
    win._file_key = lambda _p: stale
    os.remove(path)
    _write_marker_h5(path, frames, marker)
    state["sha"] = _sha256(path)


def scenario_race_precheck_swap(app, out_dir: Path) -> dict:
    """预检与登记之间换入同帧数、不同 ROI 的替换件：身份必须仍指向校验件。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    state = {"sha": "", "swapped": False}

    original_validate = win._validate_append_target

    def validate_then_swap(target, fly_mode=False):
        ok, detail, meta = original_validate(target, fly_mode)
        if ok and not state["swapped"]:
            state["swapped"] = True
            os.remove(path)
            _write_marker_h5(path, 5, "precheck-replacement")
            with h5py.File(path, "a") as f:
                f.attrs["offset_x"] = np.array([18.0])
                f.attrs["offset_y"] = np.array([40.0])
            state["sha"] = _sha256(path)
        return ok, detail, meta

    win._validate_append_target = validate_then_swap
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    with h5py.File(path, "r") as f:
        result = {
            "finished": ok,
            "swapped": state["swapped"],
            "frames": int(f["data"].shape[0]),
            "marker": f.attrs.get("marker"),
            "status": f.attrs.get("scan_status"),
            "offset_x": float(np.ravel(f.attrs.get("offset_x", [0]))[0]),
            "sha_unchanged": _sha256(path) == state["sha"],
        }
    win.close()
    app.processEvents()
    return result


def scenario_race_handle_replace_new(app, out_dir: Path) -> dict:
    """新建模式：路径检查被伪造成通过，替换仍必须由句柄身份拦住。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    state = {"sha": ""}
    original = win._write_scan_to_h5
    done = {"v": False}

    def wrapper(img, x, y, **kwargs):
        ok = original(img, x, y, **kwargs)
        if ok and not done["v"]:
            done["v"] = True
            _race_replace(win, path, 5, "race-replacement", state)
        return ok

    win._write_scan_to_h5 = wrapper
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    with h5py.File(path, "r") as f:
        result = {"finished": ok, "frames": int(f["data"].shape[0]),
                  "marker": f.attrs.get("marker"),
                  "status": f.attrs.get("scan_status"),
                  "sha_unchanged": _sha256(path) == state["sha"]}
    win.close()
    app.processEvents()
    return result


def scenario_race_handle_replace_append(app, out_dir: Path) -> dict:
    """追加模式：路径检查被伪造成通过，替换仍必须由句柄身份拦住。"""
    _write_old_scan(out_dir, frames=5)
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir, tiff_on=False)
    path = out_dir / "scandata.h5"
    state = {"sha": ""}
    original = win._write_scan_to_h5
    done = {"v": False}

    def wrapper(img, x, y, **kwargs):
        ok = original(img, x, y, **kwargs)
        if ok and not done["v"]:
            done["v"] = True
            _race_replace(win, path, 6, "race-replacement-append", state)
        return ok

    win._write_scan_to_h5 = wrapper
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    with h5py.File(path, "r") as f:
        result = {"finished": ok, "frames": int(f["data"].shape[0]),
                  "marker": f.attrs.get("marker"),
                  "status": f.attrs.get("scan_status"),
                  "sha_unchanged": _sha256(path) == state["sha"]}
    win.close()
    app.processEvents()
    return result


def scenario_race_trace_replace(app, out_dir: Path) -> dict:
    """轨迹写入前目标被替换：不得写入替换文件。"""
    path = out_dir / "scandata.h5"
    _write_marker_h5(path, 5, "original")
    win = new_window(out_dir)
    win.save_dir = str(out_dir)
    win.current_scan_h5_name = "scandata.h5"
    win._session_owns_file = True
    win._owned_file_key = win._file_key(path)
    _race_replace(win, path, 6, "trace-replacement", {"sha": ""})
    before = _sha256(path)
    trace = {
        "t_s": np.array([0.0]), "x_mm": np.array([0.0]), "y_mm": np.array([0.0]),
        "frame_idx": np.array([0], dtype=np.int32),
        "attrs": {"available": True, "n_samples": 1},
    }
    win._write_position_trace(trace, max_frames=6)
    with h5py.File(path, "r") as f:
        result = {"sha_unchanged": _sha256(path) == before,
                  "has_trace": "position_trace" in f,
                  "marker": f.attrs.get("marker")}
    win.close()
    app.processEvents()
    return result


def scenario_race_finalize_replace(app, out_dir: Path) -> dict:
    """收尾前目标被替换：不得改写替换文件。"""
    path = out_dir / "scandata.h5"
    _write_marker_h5(path, 5, "original")
    win = new_window(out_dir)
    win.save_dir = str(out_dir)
    win.current_scan_h5_name = "scandata.h5"
    win._session_owns_file = True
    win._owned_file_key = win._file_key(path)
    _race_replace(win, path, 6, "finalize-replacement", {"sha": ""})
    before = _sha256(path)
    result = win._finalize_scan_h5(True, "race-finalize")
    with h5py.File(path, "r") as f:
        out = {"sha_unchanged": _sha256(path) == before,
               "marker": f.attrs.get("marker"),
               "status": f.attrs.get("scan_status"),
               "frames": int(f["data"].shape[0]),
               "result_status": result["status"]}
    win.close()
    app.processEvents()
    return out


def scenario_resplit_copy_trace(app, out_dir: Path) -> dict:
    """对拆分副本再次拆分：轨迹帧号必须按副本的 frame_id 筛选，不能串段。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "split_tool3", ROOT / "app" / "tools" / "split_appended_scan.py"
    )
    split_tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(split_tool)
    res = _run_fly(app, out_dir, _AvailableTrace, tiff_on=False)
    path = out_dir / "scandata.h5"
    with h5py.File(path, "r") as f:
        total = int(f["data"].shape[0])
    half = total // 2
    split_tool.split_file(str(path), str(out_dir / "recovered"), [0, half, total], total)
    copy2 = out_dir / "recovered" / "scandata_session2.h5"
    with h5py.File(copy2, "r") as f:
        copy_frames = int(f["data"].shape[0])
        copy_ids = f["frame_id"][:].tolist()
    report = split_tool.split_file(
        str(copy2), str(out_dir / "resplit"), [0, copy_frames], copy_frames
    )
    with h5py.File(out_dir / "resplit" / "scandata_session1.h5", "r") as f:
        idx = f["position_trace"]["frame_idx"][:].tolist() if "position_trace" in f else []
        covers = f.attrs.get("fly_trace_covers_frames")
        samples = f.attrs.get("fly_trace_samples")
        offset = f.attrs.get("frame_id_offset")
    result = {"finished": res["finished"], "copy_ids": copy_ids,
              "trace_idx": idx, "covers": int(covers), "samples": int(samples),
              "offset": int(offset) if offset is not None else None,
              "trace": report["sessions"][0]["trace"]}
    return result


def scenario_split_coverage_partial(app, out_dir: Path) -> dict:
    """只有部分帧有轨迹：副本应重算覆盖状态，而不是沿用源文件的 covers=1。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "split_tool4", ROOT / "app" / "tools" / "split_appended_scan.py"
    )
    split_tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(split_tool)
    path = out_dir / "scandata.h5"
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((10, 64, 96), np.uint16),
                         maxshape=(None, 64, 96), chunks=(1, 64, 96),
                         compression="gzip", shuffle=True)
        f.create_dataset("x", data=np.zeros(10), maxshape=(None,), chunks=(1,))
        f.create_dataset("y", data=np.zeros(10), maxshape=(None,), chunks=(1,))
        f.create_dataset("frame_id", data=np.arange(5, 15, dtype=np.int64),
                         maxshape=(None,), dtype=np.int64, chunks=(1,))
        g = f.create_group("position_trace")
        g.create_dataset("t_s", data=np.array([0.0, 0.01]))
        g.create_dataset("frame_idx", data=np.array([5, 5], dtype=np.int32))
        g.attrs["available"] = True
        f.attrs["fly_trace_available"] = 1
        f.attrs["fly_trace_covers_frames"] = 1
    split_tool.split_file(str(path), str(out_dir / "recovered"), [0, 10], 10)
    with h5py.File(out_dir / "recovered" / "scandata_session1.h5", "r") as f:
        result = {
            "available": int(f.attrs.get("fly_trace_available")),
            "covers": int(f.attrs.get("fly_trace_covers_frames")),
            "frames_with_trace": int(f.attrs.get("fly_trace_frames_with_trace")),
            "samples": int(f.attrs.get("fly_trace_samples")),
            "offset": int(f.attrs.get("frame_id_offset")),
            "idx": f["position_trace"]["frame_idx"][:].tolist(),
        }
    return result


def scenario_split_fly(app, out_dir: Path) -> dict:
    """拆分飞扫样例：轨迹随副本复制，第二次默认独占创建失败。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "split_tool", ROOT / "app" / "tools" / "split_appended_scan.py"
    )
    split_tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(split_tool)
    res = _run_fly(app, out_dir, _AvailableTrace, tiff_on=False)
    path = out_dir / "scandata.h5"
    with h5py.File(path, "r") as f:
        total = int(f["data"].shape[0])
    report = split_tool.split_file(
        str(path), str(out_dir / "recovered"), [0, total], total
    )
    second = ""
    try:
        split_tool.split_file(str(path), str(out_dir / "recovered"), [0, total], total)
    except FileExistsError:
        second = "exists"
    result = {"finished": res["finished"], "frames": total,
              "trace": report["sessions"][0]["trace"],
              "second_run_error": second}
    return result


def scenario_write_failure(app, out_dir: Path) -> dict:
    """写盘中途失败：保留完整前缀，状态 write_failed，不报成功。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False)
    original = win._write_scan_to_h5
    state = {"calls": 0}

    def flaky(img, x, y, **kwargs):
        state["calls"] += 1
        if state["calls"] > 2:
            win._record_write_failure("simulated disk full")
            return False
        return original(img, x, y, **kwargs)

    win._write_scan_to_h5 = flaky
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    path = out_dir / "scandata.h5"
    result = {"finished": ok, "frames": frame_count(path),
              "points": len(win.scanner.x)}
    win.close()
    app.processEvents()
    return result


def scenario_missing_node(app, out_dir: Path) -> dict:
    """收尾前丢失关键节点：长度核对失败，标 aborted 并记录缺失节点。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False)
    original = win._finalize_scan_h5

    def patched(success, message):
        path = out_dir / "scandata.h5"
        if path.exists():
            with h5py.File(path, "a") as f:
                if "frame_id" in f:
                    del f["frame_id"]
        return original(success, message)

    win._finalize_scan_h5 = patched
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 90)
    result = {"finished": ok, "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_frame_time_delay(app, out_dir: Path) -> dict:
    """写盘故意变慢：帧时刻应仍是 worker 读帧时刻，与写盘延迟无关。"""
    _ANSWERS["dark"] = True
    win = new_window(out_dir, tiff_on=False,
                     camera_kwargs={"frame_interval_s": 0.02})
    original = win._write_scan_to_h5

    def slow(img, x, y, **kwargs):
        time.sleep(0.25)
        return original(img, x, y, **kwargs)

    win._write_scan_to_h5 = slow
    win.start_scan()
    ok = wait_until(app, lambda: scan_finished(win), 120)
    result = {"finished": ok, "frames": frame_count(out_dir / "scandata.h5")}
    win.close()
    app.processEvents()
    return result


def scenario_append_manual_2d(app, out_dir: Path) -> dict:
    """手动单帧（二维 /data）文件：追加前拒绝。"""
    path = out_dir / "scandata.h5"
    out_dir.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        f.create_dataset("data", data=np.zeros((64, 96), dtype=np.uint16),
                         compression="gzip", shuffle=True)
        f.attrs["acquisition"] = "手动单帧"
    _ANSWERS["dark"] = True
    _ANSWERS["target"] = "append"
    _ANSWERS["critical"] = []
    win = new_window(out_dir)
    win.start_scan()
    pump(app, 0.3)
    with h5py.File(path, "r") as f:
        ndim = f["data"].ndim
    result = {"worker_started": getattr(win, "worker", None) is not None,
              "data_ndim": ndim}
    win.close()
    app.processEvents()
    return result


def scenario_tiff_locked(app, out_dir: Path) -> dict:
    """逐帧 TIFF 被占用：TIFF 失败只警告，H5 继续写完整。"""
    raw = out_dir / "raw_data"
    raw.mkdir(parents=True, exist_ok=True)
    tif = raw / "scan_000.tif"
    tif.write_bytes(b"placeholder")
    holder = open(tif, "r+b")
    try:
        _ANSWERS["dark"] = True
        _ANSWERS["target"] = "overwrite"
        _ANSWERS["critical"] = []
        win = new_window(out_dir, tiff_on=True)
        win.start_scan()
        ok = wait_until(app, lambda: scan_finished(win), 90)
        result = {
            "finished": ok,
            "frames": frame_count(out_dir / "scandata.h5"),
            "tiff_files": len(list(raw.glob("scan_*.tif"))),
        }
        win.close()
        app.processEvents()
        return result
    finally:
        holder.close()


def scenario_readout_rate_switch(app, out_dir: Path) -> dict:
    """Andor 读出模式下拉：560 最快 / 200 低噪声切换与 H5 参数。"""
    win = new_window(out_dir, tiff_on=False)
    win._refresh_readout_rate_combo()
    combo = win.combo_readout_rate
    rates = [combo.itemText(i) for i in range(combo.count())]

    def choose(text: str) -> None:
        index = combo.findText(text)
        if index >= 0:
            combo.setCurrentIndex(index)
            pump(app, 0.12)

    choose("560 MHz - fastest readout")
    mode560 = win.camera.get_readout_mode()
    depth560 = win.bit_depth
    choose("200 MHz - lowest noise")
    mode200 = win.camera.get_readout_mode()
    depth200 = win.bit_depth
    params = win._collect_acquisition_params("scan")
    result = {
        "rates": rates,
        "mode560": mode560,
        "depth560": depth560,
        "mode200": mode200,
        "depth200": depth200,
        "h5_mode": params.get("camera_readout_mode"),
        "h5_rate": params.get("camera_readout_rate"),
    }
    win.close()
    app.processEvents()
    return result


SCENARIOS = [
    ("point_dark_on_tiff_on", scenario_point_dark_on_tiff_on),
    ("readout_rate_switch", scenario_readout_rate_switch),
    ("point_reuse_dark_tiff_off", scenario_point_reuse_dark_tiff_off),
    ("point_aborted", scenario_point_aborted),
    ("fly_trace_missing", scenario_fly_trace_missing),
    ("fly_trace_available", scenario_fly_trace_available),
    ("manual_cmi_dark", scenario_manual_dark),
    ("manual_cmi_no_dark", scenario_manual_no_dark),
    ("legacy_append", scenario_legacy_append),
    ("overwrite_cancel", scenario_overwrite_cancel),
    ("backup_locked", scenario_backup_locked),
    ("overwrite_ok", scenario_overwrite_ok),
    ("append_explicit", scenario_append_explicit),
    ("append_twice", scenario_append_twice),
    ("append_fly", scenario_append_fly),
    ("append_fly_conflict", scenario_append_fly_conflict),
    ("append_roi_mismatch", scenario_append_roi_mismatch),
    ("target_appears", scenario_target_appears),
    ("write_failure", scenario_write_failure),
    ("missing_node", scenario_missing_node),
    ("frame_time_delay", scenario_frame_time_delay),
    ("append_manual_2d", scenario_append_manual_2d),
    ("tiff_locked", scenario_tiff_locked),
    ("partial_rollback", scenario_partial_rollback),
    ("finalize_repair", scenario_finalize_repair),
    ("append_roi_offset", scenario_append_roi_offset),
    ("append_mapping", scenario_append_mapping),
    ("append_processing_state", scenario_append_processing_state),
    ("append_hw_roi", scenario_append_hw_roi),
    ("append_object_cal", scenario_append_object_cal),
    ("append_swapped", scenario_append_swapped),
    ("write_failure_middle", scenario_write_failure_middle),
    ("split_trace_no_frame_idx", scenario_split_trace_no_frame_idx),
    ("replace_after_first_new", scenario_replace_after_first_new),
    ("replace_after_first_append", scenario_replace_after_first_append),
    ("remove_after_first", scenario_remove_after_first),
    ("race_handle_replace_new", scenario_race_handle_replace_new),
    ("race_precheck_swap", scenario_race_precheck_swap),
    ("race_handle_replace_append", scenario_race_handle_replace_append),
    ("race_trace_replace", scenario_race_trace_replace),
    ("race_finalize_replace", scenario_race_finalize_replace),
    ("resplit_copy_trace", scenario_resplit_copy_trace),
    ("split_coverage_partial", scenario_split_coverage_partial),
    ("split_fly", scenario_split_fly),
]


def main_entry() -> int:
    out_root = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "samples"
    out_root = out_root.resolve()
    if out_root.exists():
        for child in out_root.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            elif child.name != "README.md":
                child.unlink()
    else:
        out_root.mkdir(parents=True)

    _install_dialog_patches()
    _install_preview_patches()
    app = QApplication.instance() or QApplication(sys.argv)

    summary = {}
    for name, func in SCENARIOS:
        scene_dir = out_root / name
        scene_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n=== {name} ===", flush=True)
        try:
            result = func(app, scene_dir)
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            result = {"error": repr(exc)}
        h5 = scene_dir / "scandata.h5"
        if h5.exists():
            result["fields"] = read_attrs(h5)
        summary[name] = result
        print(json.dumps({k: v for k, v in result.items() if k != "fields"},
                         ensure_ascii=False, default=str), flush=True)

    # 拆分演示：用 append_explicit 的追加起点作为确认边界，生成 5+4 的副本
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "split_tool", ROOT / "app" / "tools" / "split_appended_scan.py"
        )
        split_tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(split_tool)
        demo = out_root / "append_explicit" / "scandata.h5"
        with h5py.File(demo, "r") as f:
            total = int(f["data"].shape[0])
            start = int(f.attrs.get("appended_from_frame", 0))
        bounds = [0, start, total] if 0 < start < total else [0, total]
        report = split_tool.split_file(
            str(demo), str(demo.parent / "recovered"), bounds, total
        )
        summary["split_demo"] = {
            "boundaries": report["boundaries"],
            "sessions": report["sessions"],
        }
        print(f"\n拆分演示: {report['boundaries']} -> {len(report['sessions'])} 段", flush=True)
    except Exception as exc:  # noqa: BLE001
        summary["split_demo"] = {"error": repr(exc)}
        print(f"拆分演示失败: {exc}", flush=True)

    (out_root / "verification.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(f"\n样例与字段快照: {out_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_entry())
