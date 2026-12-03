"""被动记录飞扫期间的高频位置轨迹（只读，不参与扫描时序）。

优先使用 XPS 原生定时 Gathering（10 kHz 基准，Divisor 控制周期），失败时退化为
100 Hz 主机轮询，并在 attrs 中标记 source。

帧时刻优先使用相机 SDK 的逐帧硬件时间戳（PCO `timestamp bcd`，1 µs）；
没有时退回主机检测时刻，并可通过与轨迹的匹配拟合常数/逐帧延迟 τ。

写出的 H5 组 /position_trace 与现有 data/x、data/y 完全独立。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import numpy as np

_XPS_BASE_PERIOD_S = 1e-4  # Gathering Divisor=1 时约 0.1 ms（实测 ~10 kHz）


class PositionTraceRecorder:
    """记录两轴 Current/Setpoint 位置、曝光窗标记、帧位置与延迟对齐。"""

    def __init__(
        self,
        motion: Any,
        axes: tuple[int, int] = (0, 1),
        fly_axis: int = 1,
        target_period_s: float = 5e-4,
        max_samples: int = 240000,
        expected_duration_s: float = 10.0,
        pixel_size_mm: float = 0.0025,
    ) -> None:
        self.motion = motion
        self.axes = tuple(axes)
        self.fly_axis = int(fly_axis)
        self.target_period_s = max(1e-5, float(target_period_s))
        self.max_samples = int(max(1, min(max_samples, 250000)))
        self.expected_duration_s = max(0.1, float(expected_duration_s))
        self.pixel_size_mm = max(1e-6, float(pixel_size_mm))

        self.available = False
        self.reason = ""
        self.source = "none"
        self.firmware = ""
        self.divisor = 0
        self.truncated = False
        self.t0_mono = 0.0
        self.t0_epoch = 0.0

        # (host_mono, exposure_s, cam_epoch, rec_x, rec_y, counter)
        self._frame_marks: list[tuple[float, float, float, float, float, int]] = []
        self._drv = None
        self._sid = None
        self._stages: list[str] = []
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._poll: list[tuple[float, list[tuple[float, float]]]] = []

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        try:
            self._start_gathering()
            self.available = True
            self.source = "xps_gathering"
            return True
        except Exception as exc:
            self.reason = f"hardware gathering failed: {exc}"
        try:
            self._start_polling()
            self.available = True
            self.source = "polling"
            return True
        except Exception as exc:
            self.available = False
            self.reason += f"; polling failed: {exc}"
            return False

    def mark_frame(
        self,
        mono_time: float,
        exposure_s: float,
        rec_x: float | None = None,
        rec_y: float | None = None,
        cam_epoch: float | None = None,
        counter: int | None = None,
    ) -> None:
        """记录一帧（主机检测时刻、可选相机硬件时间戳、记录位置）。"""
        if not self.available:
            return
        try:
            self._frame_marks.append(
                (
                    float(mono_time),
                    max(0.0, float(exposure_s)),
                    float(cam_epoch) if cam_epoch else float("nan"),
                    float(rec_x) if rec_x is not None else float("nan"),
                    float(rec_y) if rec_y is not None else float("nan"),
                    int(counter) if counter is not None else -1,
                )
            )
        except Exception:
            pass

    def stop(self) -> dict:
        try:
            if self.source == "xps_gathering":
                return self._stop_gathering()
            if self.source == "polling":
                return self._stop_polling()
        except Exception as exc:
            self.available = False
            self.reason = f"stop failed: {exc}"
        return self._empty_result()

    # ------------------------------------------------------------------
    # 硬件 Gathering
    # ------------------------------------------------------------------
    def _setup_xps(self) -> None:
        xps = getattr(self.motion, "xps", None)
        if xps is None:
            raise RuntimeError("XPS 未连接")
        self._drv = xps._xps
        self._sid = xps._sid
        self.firmware = getattr(xps, "firmware_version", "") or ""
        stages = []
        for axis in self.axes:
            stage = (
                self.motion.axis_stage(axis)
                if hasattr(self.motion, "axis_stage") else None
            )
            if stage:
                stages.append(stage)
        if not stages:
            raise RuntimeError("没有可用的 XPS 轴")
        self._stages = stages

    def _start_gathering(self) -> None:
        self._setup_xps()
        drv, sid = self._drv, self._sid
        items: list[str] = []
        for stage in self._stages:
            items.append(f"{stage}.CurrentPosition")
            items.append(f"{stage}.SetpointPosition")

        divisor = max(1, int(round(self.target_period_s / _XPS_BASE_PERIOD_S)))
        needed = self.expected_duration_s / (divisor * _XPS_BASE_PERIOD_S)
        if needed > self.max_samples:
            divisor = int(np.ceil(divisor * needed / self.max_samples))
        max_points = min(self.max_samples, 250000)

        err, msg = drv.GatheringReset(sid)
        if err:
            raise RuntimeError(f"GatheringReset: {msg}")
        err, msg = drv.GatheringConfigurationSet(sid, items)
        if err:
            raise RuntimeError(f"GatheringConfigurationSet: {msg}")
        err, msg = drv.GatheringRun(sid, max_points, divisor)
        if err:
            raise RuntimeError(f"GatheringRun: {msg}")
        self.t0_mono = time.monotonic()
        self.t0_epoch = time.time()
        self.divisor = divisor
        self._max_points = max_points

    def _stop_gathering(self) -> dict:
        drv, sid = self._drv, self._sid
        try:
            drv.GatheringStop(sid)
        except Exception:
            pass
        elapsed = max(1e-6, time.monotonic() - self.t0_mono)
        err, count, _max_count = drv.GatheringCurrentNumberGet(sid)
        count = int(count) if not err else 0
        self.truncated = count >= self._max_points

        chunks: list[str] = []
        idx = 0
        chunk = 1000
        while idx < count:
            n = min(chunk, count - idx)
            err, text = drv.GatheringDataMultipleLinesGet(sid, idx, n)
            if err and n > 1:
                chunk = max(1, n // 2)
                continue
            if err or not text:
                break
            chunks.append(text)
            idx += len(text.splitlines())
        lines = "".join(chunks).splitlines()
        values: list[float] = []
        for line in lines:
            try:
                values.extend(float(v) for v in line.split(";"))
            except ValueError:
                continue
        n_cols = 2 * len(self._stages)
        arr = np.asarray(values, dtype=np.float64)
        if n_cols <= 0 or arr.size % n_cols != 0:
            arr = arr[: arr.size // n_cols * n_cols] if n_cols else np.empty(0)
        arr = arr.reshape(-1, n_cols) if n_cols and arr.size else np.empty((0, n_cols))

        n = arr.shape[0]
        rate = n / elapsed if n else 1.0 / (self.divisor * _XPS_BASE_PERIOD_S)
        t = np.arange(n, dtype=np.float64) / max(1e-6, rate)

        cur = np.full((n, 2), np.nan)
        cmd = np.full((n, 2), np.nan)
        for i, _axis in enumerate(self.axes[: len(self._stages)]):
            cur[:, i] = arr[:, 2 * i]
            cmd[:, i] = arr[:, 2 * i + 1]
        return self._finalize(t, cur, cmd, rate, "xps_gathering")

    # ------------------------------------------------------------------
    # 轮询降级
    # ------------------------------------------------------------------
    def _start_polling(self) -> None:
        self._setup_xps()
        drv, sid = self._drv, self._sid
        stages = self._stages
        self._poll = []
        self._stop_evt.clear()
        self.t0_mono = time.monotonic()
        self.t0_epoch = time.time()
        self.divisor = 0

        def loop() -> None:
            while not self._stop_evt.is_set():
                start = time.monotonic()
                values: list[tuple[float, float]] = []
                for stage in stages:
                    try:
                        _, cur = drv.GroupPositionCurrentGet(sid, stage, 1)
                        _, cmd = drv.GroupPositionSetpointGet(sid, stage, 1)
                        values.append((float(cur), float(cmd)))
                    except Exception:
                        values.append((float("nan"), float("nan")))
                self._poll.append((time.monotonic() - self.t0_mono, values))
                rest = 0.01 - (time.monotonic() - start)
                if rest > 0:
                    time.sleep(rest)

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        time.sleep(0.05)
        if not self._poll:
            raise RuntimeError("轮询未取到样本")

    def _stop_polling(self) -> dict:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        samples = list(self._poll)
        n = len(samples)
        t = np.zeros(n)
        cur = np.full((n, 2), np.nan)
        cmd = np.full((n, 2), np.nan)
        for i, (dt, values) in enumerate(samples):
            t[i] = dt
            for j, (c, s) in enumerate(values[:2]):
                cur[i, j] = c
                cmd[i, j] = s
        rate = n / max(1e-6, t[-1]) if n > 1 else 0.0
        return self._finalize(t, cur, cmd, rate, "polling")

    # ------------------------------------------------------------------
    # 帧时刻、窗口与对齐
    # ------------------------------------------------------------------
    def _frame_times(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, str]:
        """返回 (帧时刻相对 t0, 曝光, 帧位置[N,2]) 及时间来源。"""
        if not self._frame_marks:
            return np.empty(0), np.empty(0), np.empty((0, 2)), "host_detect"
        marks = np.asarray(self._frame_marks, dtype=np.float64)
        mono = marks[:, 0]
        exp = marks[:, 1]
        cam = marks[:, 2]
        rec = marks[:, 3:5]

        valid = np.isfinite(cam) & (cam > 0)
        if np.count_nonzero(valid) >= 3:
            first = np.flatnonzero(valid)[0]
            base = cam[first] - (mono[first] - self.t0_mono)
            frame_t = np.where(valid, cam - base, mono - self.t0_mono)
            src = "sdk_metadata"
        else:
            frame_t = mono - self.t0_mono
            src = "host_detect"
        return frame_t, exp, rec, src

    @staticmethod
    def _interp(trace_t: np.ndarray, values: np.ndarray, t: np.ndarray) -> np.ndarray:
        return np.interp(t, trace_t, values, left=np.nan, right=np.nan)

    def _window_stats(
        self,
        t: np.ndarray,
        cur: np.ndarray,
        frame_t: np.ndarray,
        exp: np.ndarray,
        window_start: np.ndarray,
    ) -> tuple[list[float], list[float], list[float]]:
        """逐帧窗口：L（拟合斜率 × 曝光）、均值位置、速度。"""
        fly = 0 if self.fly_axis == 0 else 1
        L: list[float] = []
        mean: list[float] = []
        speed: list[float] = []
        pos = cur[:, fly]
        for j in range(frame_t.size):
            m = (t >= window_start[j]) & (t <= window_start[j] + exp[j])
            vals = pos[m]
            ok = np.isfinite(vals)
            if np.count_nonzero(ok) >= 2:
                ts = t[m][ok]
                vs = vals[ok]
                slope = float(np.polyfit(ts, vs, 1)[0])
                L.append(abs(slope) * float(exp[j]))
                speed.append(abs(slope))
                mean.append(float(vs.mean()))
            else:
                L.append(float("nan"))
                speed.append(float("nan"))
                mean.append(float("nan"))
        return L, mean, speed


    # ------------------------------------------------------------------
    # 结果
    # ------------------------------------------------------------------
    def _finalize(
        self,
        t: np.ndarray,
        cur: np.ndarray,
        cmd: np.ndarray,
        rate: float,
        source: str,
    ) -> dict:
        if t.size == 0:
            self.available = False
            if not self.reason:
                self.reason = "no samples"
            return self._empty_result()

        frame_t, exp, rec, frame_src = self._frame_times()
        n_frames = frame_t.size

        # 时间戳语义（曝光开始/结束）只影响加减速段：用“读完图后采到的记录位置”
        # 与轨迹做粗判，取偏差更小的定义。该记录位置含读出抖动，只用于选语义。
        def median_dev(offsets: np.ndarray) -> float:
            if n_frames < 3:
                return float("inf")
            tc = frame_t + offsets
            px = self._interp(t, cur[:, 0], tc)
            py = self._interp(t, cur[:, 1], tc)
            d = np.hypot(rec[:, 0] - px, rec[:, 1] - py)
            d = d[np.isfinite(d)]
            return float(np.median(d)) if d.size else float("inf")

        dev_start = median_dev(exp / 2.0)   # 若时间戳=曝光开始，窗口中心在 t+exp/2
        dev_end = median_dev(-exp / 2.0)    # 若时间戳=曝光结束，窗口中心在 t-exp/2
        # PCO 未在文档中写死该语义；窗口固定按“时间戳=曝光开始”处理
        # （[t, t+exp]）。两种假设的偏差都存进 attrs 供核查，避免结果随数据漂移。
        ref = "exposure_start"
        window_start = frame_t

        frame_idx = np.full(t.shape, -1, dtype=np.int32)
        exposure = np.zeros(t.shape, dtype=np.uint8)
        for j in range(n_frames):
            mask = (t >= window_start[j]) & (t <= window_start[j] + exp[j])
            frame_idx[mask] = j
            exposure[mask] = 1

        L, wmean, wspeed = self._window_stats(t, cur, frame_t, exp, window_start)
        L_arr = np.asarray(L, dtype=np.float64)
        finite_L = L_arr[np.isfinite(L_arr) & (L_arr > 0)]
        # 端点帧：L 明显低于巡航值（巡航参考取 75 分位，阈值不低于 8 µm）
        ref_L = float(np.nanpercentile(finite_L, 75)) if finite_L.size else 0.0
        threshold = max(8e-6, 0.85 * ref_L) if finite_L.size else 8e-6
        end_flag = (np.isfinite(L_arr) & (L_arr < threshold)) | ~np.isfinite(L_arr)
        end_flag = end_flag.astype(np.uint8)
        cruise_mask = ~end_flag.astype(bool)
        cruise_L = L_arr[cruise_mask & np.isfinite(L_arr)]
        median_L_cruise_um = (
            float(np.median(cruise_L) * 1000.0) if cruise_L.size else float("nan")
        )
        median_L_all_um = (
            float(np.median(finite_L) * 1000.0) if finite_L.size else float("nan")
        )

        mean_arr = np.asarray(wmean, dtype=np.float64)
        absd = np.abs(np.diff(mean_arr))
        absd_valid = absd[np.isfinite(absd)]
        spacing_all = (
            float(np.median(absd_valid)) if absd_valid.size else float("nan")
        )
        spacing_cruise = float("nan")
        if np.count_nonzero(cruise_mask) > 3:
            md = np.abs(np.diff(mean_arr[cruise_mask]))
            md = md[np.isfinite(md)]
            if md.size >= 3:
                p75 = float(np.percentile(md, 75))
                sel = md[(md > 0.75 * p75) & (md < 1.25 * p75)]
                spacing_cruise = float(np.median(sel if sel.size >= 3 else md))
        period_s = float(np.median(np.diff(frame_t))) if n_frames > 2 else float("nan")
        speed_arr = np.asarray(wspeed, dtype=np.float64)
        speed_valid = speed_arr[np.isfinite(speed_arr)]
        median_speed = (
            float(np.median(speed_valid)) if speed_valid.size else float("nan")
        )

        # 帧位置不再单独采样：直接在 2 kHz 轨迹上按帧时刻插值（唯一的位置来源）。
        stage = np.full((n_frames, 2), np.nan)
        if n_frames:
            stage[:, 0] = self._interp(t, cur[:, 0], frame_t)
            stage[:, 1] = self._interp(t, cur[:, 1], frame_t)
        raw_dev = np.hypot(rec[:, 0] - stage[:, 0], rec[:, 1] - stage[:, 1])
        raw_dev = raw_dev[np.isfinite(raw_dev)]
        raw_median_um = float(np.median(raw_dev) * 1000.0) if raw_dev.size else float("nan")
        raw_p95_um = float(np.percentile(raw_dev, 95) * 1000.0) if raw_dev.size else float("nan")
        step2_um = 0.0 if n_frames else float("nan")
        step2_px = 0.0 if n_frames else float("nan")

        clock_offset_s = float("nan")
        marks = np.asarray(self._frame_marks, dtype=np.float64) if self._frame_marks else np.empty((0, 6))
        if marks.size:
            cam = marks[:, 2]
            mono = marks[:, 0]
            ok = np.isfinite(cam) & (cam > 0)
            if np.count_nonzero(ok) >= 2:
                clock_offset_s = float(np.median(cam[ok] - mono[ok]))

        result = {
            "t_s": t.astype(np.float64),
            "x_mm": cur[:, 0].astype(np.float64),
            "y_mm": cur[:, 1].astype(np.float64),
            "x_cmd_mm": cmd[:, 0].astype(np.float64),
            "y_cmd_mm": cmd[:, 1].astype(np.float64),
            "exposure": exposure,
            "frame_idx": frame_idx,
            "frame_time_s": frame_t.astype(np.float64),
            "frame_exposure_s": exp.astype(np.float64),
            "t_detect_s": np.asarray(
                [(m[0] - self.t0_mono) for m in self._frame_marks], dtype=np.float64
            ) if self._frame_marks else np.empty(0),
            "stage_x_mm": stage[:, 0],
            "stage_y_mm": stage[:, 1],
            "raw_x_mm": rec[:, 0],
            "raw_y_mm": rec[:, 1],
            "raw_dev_um": raw_dev * 1000.0,
            "L_um": L_arr * 1000.0,
            "end_frame": end_flag,
            "attrs": {
                "rate_hz": float(rate),
                "source": source,
                "controller": "NewportXPS",
                "firmware": self.firmware,
                "t0_epoch": self.t0_epoch,
                "n_samples": int(t.size),
                "available": True,
                "window_source": "host_clock",
                "camera_ttl": False,
                "frame_time_src": frame_src,
                "timestamp_ref": ref,
                "frame_pos_source": "trace_interp",
                "clock_offset_s": clock_offset_s,
                "divisor": int(self.divisor),
                "truncated": bool(self.truncated),
                "fly_axis": int(self.fly_axis),
                "pixel_size_mm": self.pixel_size_mm,
                "median_window_L_um": median_L_cruise_um,
                "median_window_L_cruise_um": median_L_cruise_um,
                "median_window_L_all_um": median_L_all_um,
                "L_definition": "slope_fit_times_exposure",
                "median_window_spacing_mm": spacing_cruise,
                "spacing_cruise_measured_mm": spacing_cruise,
                "spacing_all_measured_mm": spacing_all,
                "median_window_speed_mm_s": median_speed,
                "window_stats_valid_frames": int(speed_valid.size),
                "window_stats_note": (
                    ""
                    if speed_valid.size
                    else "曝光窗内有效轨迹样本不足（每帧 <2 点），"
                    "median_window_* 为 NaN；可增大曝光或提高轨迹采样率"
                ),
                "frame_period_median_s": period_s,
                "raw_pos_median_um": raw_median_um,
                "raw_pos_p95_um": raw_p95_um,
                "raw_dev_if_start_um": float(dev_start) * 1000.0 if np.isfinite(dev_start) else float("nan"),
                "raw_dev_if_end_um": float(dev_end) * 1000.0 if np.isfinite(dev_end) else float("nan"),
                "step2_residual_um": step2_um,
                "step2_residual_px": step2_px,
                "end_frame_threshold_um": float(threshold) * 1000.0,
                "window_note": "window = [frame_time, frame_time+exposure]; frame_time from PCO timestamp bcd",
                "frame_time_note": "sdk_metadata: camera clock mapped to trace clock via first-frame offset; host_detect: perf_counter at read",
                "stage_pos_note": "stage_x_mm/stage_y_mm = trace interpolated at frame_time (absolute stage coordinates)",
            },
        }
        return result

    def _empty_result(self) -> dict:
        empty = np.empty(0, dtype=np.float64)
        return {
            "t_s": empty,
            "x_mm": empty,
            "y_mm": empty,
            "x_cmd_mm": empty,
            "y_cmd_mm": empty,
            "exposure": np.empty(0, dtype=np.uint8),
            "frame_idx": np.empty(0, dtype=np.int32),
            "frame_time_s": empty,
            "frame_exposure_s": empty,
            "t_detect_s": empty,
            "stage_x_mm": empty,
            "stage_y_mm": empty,
            "raw_x_mm": empty,
            "raw_y_mm": empty,
            "raw_dev_um": empty,
            "L_um": empty,
            "end_frame": np.empty(0, dtype=np.uint8),
            "attrs": {
                "rate_hz": 0.0,
                "source": "none",
                "controller": "NewportXPS",
                "firmware": self.firmware,
                "t0_epoch": self.t0_epoch,
                "n_samples": 0,
                "available": False,
                "window_source": "host_clock",
                "camera_ttl": False,
                "frame_time_src": "none",
                "frame_pos_source": "trace_interp",
                "divisor": int(self.divisor),
                "truncated": False,
                "fly_axis": int(self.fly_axis),
                "reason": self.reason or "trace not available",
            },
        }
