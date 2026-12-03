"""离线夹具：假相机与假位移台。

用于在没有硬件时通过 ``LogicWindow`` 的真实代码路径跑逐点、飞扫和手动单帧，
验证 H5 字段、暗场分支、TIFF 开关和中断处理。只实现采集流程实际调用的接口。
"""

from __future__ import annotations

import threading
import time

import numpy as np


class FakeCamera:
    """最小相机实现：返回带渐变和暗噪声的 uint16 图像。

    第 1 次读取最暗（模拟暗场），之后逐帧变亮，便于验证扣暗前后差异。
    """

    supports_software_trigger = False
    read_waits_for_new_frame = False
    trigger_mode_settle_s = 0.0
    can_set_frame_period = False

    def __init__(
        self,
        height: int = 120,
        width: int = 160,
        bit_depth: int = 16,
        frame_interval_s: float = 0.004,
        pixel_size_um: float = 6.5,
        serial: str = "SIM-0001",
        model: str = "SIM-CAM 160x120",
        base: int = 900,
        brighten_step: int = 40,
    ) -> None:
        self.height = int(height)
        self.width = int(width)
        self.bit_depth = int(bit_depth)
        self.frame_interval_s = float(frame_interval_s)
        self.pixel_size_um = float(pixel_size_um)
        self.pixel_size_source = f"型号表({model})"
        self.serial_number = serial
        self.camera_model = model
        self.is_open = True
        self.is_grabbing = True
        self._base = int(base)
        self._step = int(brighten_step)
        self._count = 0
        self._lock = threading.Lock()
        self.last_timestamp_s = None
        self.last_image_counter = None
        # 模拟 Zyla：560 MHz 由 PixelReadoutRateMapper 暴露，实际 PixelReadoutRate 仍是 280
        self.readout_rate_options = ["10 MHz", "100 MHz", "200 MHz", "280 MHz"]
        self.readout_rate = "280 MHz"
        self.readout_mode_options = [
            "200 MHz - lowest noise", "560 MHz - fastest readout",
        ]
        self.readout_mode = "200 MHz - lowest noise"

    def readout_rates(self):
        return list(self.readout_rate_options)

    def get_readout_rate(self):
        return self.readout_rate

    def readout_modes(self):
        return list(self.readout_mode_options)

    def get_readout_mode(self):
        return self.readout_mode

    def set_readout_mode(self, mode):
        wanted = str(mode or "").strip().lower()
        target = next(
            (m for m in self.readout_mode_options if m.lower() == wanted), None
        )
        if target is None:
            raise RuntimeError(f"不支持的读出模式 {mode}")
        self.readout_mode = target
        return target

    def set_readout_rate(self, rate):
        wanted = str(rate or "").strip().lower()
        target = next(
            (r for r in self.readout_rate_options if r.lower() == wanted), None
        )
        if target is None:
            raise RuntimeError(f"不支持的读出速率 {rate}")
        self.readout_rate = target
        return target

    def get_bit_depth(self):
        return self.bit_depth

    def _make_image(self) -> np.ndarray:
        with self._lock:
            level = self._base + min(self._count, 20) * self._step
            self._count += 1
            counter = self._count
        rng = np.random.default_rng(counter)
        ramp = np.linspace(0, 40, self.width, dtype=np.float32)[None, :]
        img = level + ramp + rng.normal(0, 3, (self.height, self.width))
        img = np.clip(img, 0, (1 << self.bit_depth) - 1)
        return img.astype(np.uint16)
    # -- Camera API used by main.py -----------------------------------
    def read_newest_image(self):
        if self.frame_interval_s > 0:
            time.sleep(self.frame_interval_s)
        img = self._make_image()
        self.last_timestamp_s = time.time()
        self.last_image_counter = self._count
        return img

    def set_trigger_mode(self, mode: str) -> None:
        self._trigger_mode = mode

    def trigger(self) -> None:
        return None

    def set_ex_time(self, seconds: float) -> None:
        self._exposure_s = float(seconds)

    def get_ex_time(self) -> float:
        return getattr(self, "_exposure_s", 0.01)

    def flush_image_queue(self) -> bool:
        return True

    def get_bit_depth(self) -> int:
        return self.bit_depth

    def get_frame_period(self) -> float:
        return self.frame_interval_s + 0.005

    def get_sensor_size(self):
        return (self.width, self.height)

    def close(self) -> None:
        self.is_open = False


class FakeMotion:
    """最小位移台实现：瞬时定位 + 按速度模拟飞扫轴的连续运动。"""

    is_initialized = True

    def __init__(self, x: float = 10.0, y: float = 20.0, max_velocity: float = 2.5) -> None:
        self._pos = {0: float(x), 1: float(y)}
        self._vel = {0: float(max_velocity), 1: float(max_velocity)}
        self._max_vel = float(max_velocity)
        self._moving: dict[int, tuple[float, float, float, float]] = {}
        self._lock = threading.Lock()

    # -- positions ----------------------------------------------------
    def get_position(self, axis: int) -> float:
        axis = int(axis)
        with self._lock:
            move = self._moving.get(axis)
            if move is None:
                return self._pos[axis]
            start, target, t0, speed = move
            travelled = max(0.0, speed * (time.monotonic() - t0))
            distance = abs(target - start)
            if distance <= 0 or travelled >= distance:
                self._pos[axis] = target
                self._moving.pop(axis, None)
                return target
            sign = 1.0 if target >= start else -1.0
            self._pos[axis] = start + sign * travelled
            return self._pos[axis]

    def move_by(self, distance: float, axis: int) -> None:
        with self._lock:
            self._pos[int(axis)] = self._pos[int(axis)] + float(distance)

    def move_to(self, position: float, axis: int) -> None:
        with self._lock:
            self._pos[int(axis)] = float(position)
            self._moving.pop(int(axis), None)

    # -- fly scan -----------------------------------------------------
    def move_axis_async(self, axis: int, target: float) -> int:
        """阻塞到到位（与真实控制器一致），位置由 get_position 按时间插值。"""
        axis = int(axis)
        start = self.get_position(axis)
        speed = max(1e-6, self._vel.get(axis, self._max_vel))
        with self._lock:
            self._moving[axis] = (start, float(target), time.monotonic(), speed)
        while True:
            if self.get_position(axis) == float(target):
                break
            if axis not in self._moving:
                break
            time.sleep(0.002)
        return 0

    def abort_axis(self, axis: int) -> None:
        with self._lock:
            self._moving.pop(int(axis), None)

    def axis_velocity(self, axis: int) -> float:
        return self._vel.get(int(axis), self._max_vel)

    def set_axis_velocity(self, axis: int, velocity: float) -> None:
        self._vel[int(axis)] = float(velocity)

    def axis_accel(self, axis: int) -> float:
        return 7.5

    def axis_max_velocity(self, axis: int) -> float:
        return self._max_vel

    def axis_margin(self, axis: int) -> float:
        return 10.0

    def close(self) -> None:
        return None
