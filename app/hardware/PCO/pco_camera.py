"""Adapt the official pco 2.6 SDK to the acquisition application's Camera API."""

from __future__ import annotations

import math
import os
import time
from typing import Any

import numpy as np

from camera import Camera
import pixel_size_table


def _load_backend() -> Any:
    try:
        import pco
    except (ImportError, OSError) as exc:
        raise RuntimeError(
            "PCO 库加载失败：请安装 hardware/PCO/PCO_SW_PCOPYTHON.zip 中的 "
            "pco-2.6.0-py3-none-win_amd64.whl（python -m pip install <该 whl>），"
            "并确认相机驱动已安装、Camware 已关闭。"
        ) from exc
    return pco


class PCOCamera(Camera):
    """Continuous preview and software-triggered scanning, with times in seconds.

    Like the other adapters, callers must serialize camera access (the GUI uses
    camera_lock and stops preview before scanning). No SDK calls run at import.
    """

    supports_software_trigger = True
    read_waits_for_new_frame = True
    trigger_mode_settle_s = 0.0
    # 像元不写死：打开后按传感器尺寸/型号表推断（见 _detect_pixel_size），
    # 推断不出时留 None，由界面询问后写回 pixel_sizes.json。
    pixel_size_um: float | None = None
    pixel_size_source = ""
    pixel_size_key = ""
    _LATEST_IMAGE = 0xFFFFFFFF

    def __init__(
        self,
        serial_number: int | None = None,
        interface: str | None = None,
        frame_timeout_s: float = 5.0,
        buffer_count: int = 8,
        backend: Any | None = None,
    ) -> None:
        super().__init__()
        if not math.isfinite(frame_timeout_s) or frame_timeout_s <= 0:
            raise ValueError("frame_timeout_s 必须为有限正数")
        if isinstance(buffer_count, bool) or not isinstance(buffer_count, int) or buffer_count < 4:
            raise ValueError("PCO 环形缓冲 buffer_count 必须为不小于 4 的整数")
        self.cam = None
        self.is_open = False
        self.is_grabbing = False
        self._trigger_mode = "continuous"
        self._frame_timeout_s = float(frame_timeout_s)
        self._buffer_count = buffer_count
        self._last_image_number = 0
        self._sw_frame_period: float | None = None
        self._sw_natural: float | None = None
        self._requested_frame_period: float | None = None
        self._next_release = 0.0
        self.last_metadata: dict = {}
        pco = backend if backend is not None else _load_backend()
        try:
            self.cam = pco.Camera(serial=serial_number, interface=interface)
            self.cam.configuration = {"trigger": "auto sequence", "acquire": "auto"}
            # PCO 的 ascii 时间戳是“烧录”到图像左上角的文字，会饱和前几行，
            # 必须关闭；关闭后元数据里仍然有 timestamp bcd，可继续做逐帧计时。
            self.timestamp_overlay = False
            try:
                self.cam.configuration = {"timestamp": "off"}
            except Exception as exc:
                print(f"PCO 关闭时间戳叠加失败（可忽略）：{exc}")
            # 打开逐帧硬件时间戳（PCO 元数据 timestamp bcd，1 µs 分辨率）
            self.supports_hardware_timestamp = False
            try:
                mode = self.cam.sdk.get_timestamp_mode()
                self.supports_hardware_timestamp = bool(mode.get("timestamp mode"))
            except Exception:
                pass
            self.last_timestamp_s: float | None = None
            self.last_image_counter: int | None = None
            # 像元：环境变量 → 传感器尺寸 → 型号表；都查不到就留 None，由界面询问
            desc = self.cam.description or {}
            self.pixel_size_key = str(desc.get("type") or "").strip()
            self.pixel_size_um, self.pixel_size_source = self._detect_pixel_size()
            self.is_open = True
            # panda 固件没有硬件帧率/延迟命令，帧周期用软件限帧实现
            # （可设定的最小周期 = 相机自然周期 = 曝光 + 读出）。
            self.can_set_frame_period = True
            self.software_frame_period = True
        except Exception as exc:
            if self.cam is not None:
                try:
                    self.cam.close()
                except Exception:
                    pass
                self.cam = None
            raise RuntimeError(
                f"PCO 相机连接或初始化失败，请检查驱动、连接并关闭 Camware：{exc}"
            ) from exc

    def _detect_pixel_size(self) -> tuple[float | None, str]:
        """推断像元尺寸，返回 ``(µm, 来源)``；都推断不出时返回 ``(None, "未知型号")``。

        优先级：环境变量 ``PCO_PIXEL_SIZE_UM`` → 传感器尺寸
        （pco.panda 4.2：2048×2048→6.5 µm；panda 26：5120×5120→2.5 µm）
        → ``pixel_sizes.json`` 按型号查。查不到的机型由界面询问后写回表里。
        """
        override = os.environ.get("PCO_PIXEL_SIZE_UM")
        if override:
            try:
                return float(override), "环境变量 PCO_PIXEL_SIZE_UM"
            except ValueError:
                print(f"警告：PCO_PIXEL_SIZE_UM 不是数字（{override!r}），已忽略")

        desc = self.cam.description or {}
        geometry = (
            int(desc.get("max width") or 0),
            int(desc.get("max height") or 0),
        )
        if geometry == (2048, 2048):
            return 6.5, "传感器 2048×2048"
        if geometry == (5120, 5120):
            return 2.5, "传感器 5120×5120"

        hit = pixel_size_table.lookup(getattr(self, "pixel_size_key", ""))
        if hit is not None:
            um, matched = hit
            return um, f"型号表({matched})"
        return None, "未知型号"

    def set_pixel_size_um(self, um: float, remember: bool = True) -> None:
        """手动指定像元（µm）；remember=True 时按型号写回像元表，下次自动匹配。"""
        um = float(um)
        if not math.isfinite(um) or not 0.01 <= um <= 1000:
            raise ValueError(f"像元大小超出范围（0.01–1000 µm）: {um}")
        self.pixel_size_um = um
        self.pixel_size_source = "手动"
        key = getattr(self, "pixel_size_key", "")
        if remember and key:
            path = pixel_size_table.remember(key, um)
            self.pixel_size_source = f"手动(已写入 {path.name})"

    def _require_open_camera(self) -> Any:
        if not self.is_open or self.cam is None:
            raise RuntimeError("PCO 相机未打开或已关闭")
        return self.cam

    def start_acquisition(self) -> None:
        camera = self._require_open_camera()
        if self.is_grabbing:
            self._recording_status()
            return
        try:
            camera.record(number_of_images=self._buffer_count, mode="ring buffer")
        except Exception as exc:
            # record() can allocate/start the recorder before reporting failure.
            try:
                camera.stop()
            except Exception:
                pass
            raise RuntimeError(f"PCO 启动采集失败：{exc}") from exc
        self.is_grabbing = True
        self._last_image_number = 0
        self._next_release = 0.0
        self.last_metadata = {}

    def stop_acquisition(self) -> None:
        if self.cam is not None:
            # Also stop after a partial start or an unexpected recorder failure.
            self.cam.stop()
        self.is_grabbing = False
        self._last_image_number = 0

    def stop_acquistion(self) -> None:
        """Compatibility with the original adapter's misspelled method."""
        self.stop_acquisition()

    def set_ex_time(self, ex_time: float) -> None:
        exposure = float(ex_time)
        if not math.isfinite(exposure) or exposure <= 0:
            raise ValueError("曝光时间必须为有限正数，单位为秒")
        camera = self._require_open_camera()
        desc = camera.description
        low = float(desc.get("min exposure time") or 0.0)
        high = float(desc.get("max exposure time") or 0.0)
        if (low and exposure < low * 0.999) or (high and exposure > high * 1.001):
            raise ValueError(
                f"PCO 曝光范围 {low * 1000:.3f}–{high * 1000:.1f} ms，"
                f"当前设置 {exposure * 1000:.3f} ms 超出范围"
            )
        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            camera.exposure_time = exposure
        finally:
            # Recreate the recorder so old-exposure frames cannot be returned.
            if was_grabbing:
                self.start_acquisition()
        # 曝光改变会改变自然帧周期，软件限帧按原目标重新量化
        self._refresh_sw_period()

    def info(self) -> dict:
        """相机型号/接口/像素尺寸/曝光范围等，便于日志排查。"""
        desc = self._require_open_camera().description
        return {
            "type": desc.get("type"),
            "serial": desc.get("serial"),
            "interface": desc.get("interface type"),
            "width": desc.get("max width"),
            "height": desc.get("max height"),
            "bit_resolution": desc.get("bit resolution"),
            "pixel_um": self.pixel_size_um,
            "pixel_source": self.pixel_size_source,
            "min_exposure_ms": round(float(desc.get("min exposure time") or 0) * 1000, 3),
            "max_exposure_ms": round(float(desc.get("max exposure time") or 0) * 1000, 1),
        }

    def get_ex_time(self) -> float:
        return float(self._require_open_camera().exposure_time)

    def set_trigger_mode(self, mode: str) -> None:
        normalized = mode.strip().lower()
        if normalized not in {"continuous", "software"}:
            raise ValueError("触发模式仅支持 'continuous' 或 'software'")
        camera = self._require_open_camera()
        if normalized == self._trigger_mode:
            return
        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            camera.configuration = {
                "trigger": "software trigger" if normalized == "software" else "auto sequence"
            }
            self._trigger_mode = normalized
        finally:
            if was_grabbing:
                self.start_acquisition()

    def trigger(self) -> None:
        camera = self._require_open_camera()
        if self._trigger_mode != "software":
            raise RuntimeError("请先调用 set_trigger_mode('software') 再触发")
        if not self.is_grabbing:
            self.start_acquisition()
        self._recording_status()
        result = camera.sdk.force_trigger()
        if result["triggered"] != "successful":
            raise RuntimeError("PCO 软件触发未被接受，相机可能仍在曝光或读出")

    def _recording_status(self) -> dict:
        status = self._require_open_camera().rec.get_status()
        error = status["dwLastError"]
        if error:
            raise RuntimeError(f"PCO Recorder 采集错误：0x{error:08X}")
        if not status["bIsRunning"]:
            raise RuntimeError("PCO Recorder 已停止，请停止采集后重新启动并检查相机连接")
        return status

    def _wait_for_count(self, target: int, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            if self._recording_status()["dwProcImgCount"] >= target:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"PCO 等待新图像超时（{timeout:.3f} 秒，{self._trigger_mode} 模式）；"
                    "请检查相机连接、曝光时间及触发信号"
                )
            time.sleep(0.001)

    def wait_for_frame(self, nframes: int = 1, timeout: float | None = None) -> None:
        """Wait for nframes after the last read/flush, without consuming an image."""
        if isinstance(nframes, bool) or not isinstance(nframes, int) or nframes < 1:
            raise ValueError("nframes 必须为正整数")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout 必须为有限正数")
        if not self.is_grabbing:
            self.start_acquisition()
        if timeout is None:
            # Allow long exposures/readout plus transport overhead.
            timeout = max(self._frame_timeout_s, nframes * self.get_frame_period() + 2.0)
        self._wait_for_count(self._last_image_number + nframes, timeout)

    def _wait_release_slot(self, camera: Any, target: float) -> None:
        """等到下一个软件帧周期节拍；期间丢弃多余帧以免 recorder 缓冲堆积。

        节拍按固定网格推进（tick += target），读图耗时不会累积到间隔里。
        """
        now = time.monotonic()
        if self._next_release <= 0.0:
            self._next_release = now
        tick = self._next_release
        if tick + target < now:  # 落后超过一个周期，重新对齐
            tick = now
        natural = max(0.005, self._sw_natural or self._natural_frame_period())
        while True:
            remaining = tick - time.monotonic()
            if remaining <= 0:
                break
            if remaining > natural * 2.0:
                # 距节拍还早（至少还能再来两帧）：读掉一帧直接丢弃，保持队列流动
                self.wait_for_frame()
                _, meta = camera.image(
                    image_index=self._LATEST_IMAGE, data_format="Mono16"
                )
                number = int(meta["recorder image number"])
                self._last_image_number = max(self._last_image_number, number)
                continue
            # 一段整睡，避免小步睡眠累积误差（帧间隔会偏大）
            time.sleep(remaining)
        # 下一个节拍在本次返回之后再排，避免读图耗时累积到间隔里
        return

    def read_newest_image(self) -> np.ndarray:
        """Wait for an unread frame; software-throttle to the requested period."""
        camera = self._require_open_camera()
        target = self._sw_frame_period
        tick = 0.0
        if target:
            self._wait_release_slot(camera, target)
            tick = time.monotonic()
            # 节拍到了就直接取最新帧；不要再等“下一帧”，否则返回时刻会被
            # 相机自然帧率量化成 70/140 ms 的抖动
            try:
                image, metadata = camera.image(
                    image_index=self._LATEST_IMAGE, data_format="Mono16"
                )
            except Exception:
                self.wait_for_frame()
                image, metadata = camera.image(
                    image_index=self._LATEST_IMAGE, data_format="Mono16"
                )
        else:
            self.wait_for_frame()
            image, metadata = camera.image(
                image_index=self._LATEST_IMAGE, data_format="Mono16"
            )
        number = int(metadata["recorder image number"])
        if number <= self._last_image_number and target:
            # 节拍正好落在两帧之间，等一帧新的
            self.wait_for_frame()
            image, metadata = camera.image(
                image_index=self._LATEST_IMAGE, data_format="Mono16"
            )
            number = int(metadata["recorder image number"])
        if number <= self._last_image_number:
            raise RuntimeError("PCO 返回了重复帧，请重新启动采集")
        self._last_image_number = number
        if target:
            # 以“节拍时刻”为基准推进，读图耗时不累积到帧间隔里
            self._next_release = tick + target
        if image is None or image.ndim != 2 or image.size == 0:
            raise RuntimeError("PCO 返回了空图像或非二维图像")
        # Own the memory even if a subsequent SDK call reuses its image buffer.
        result = np.array(image, copy=True)
        self.last_metadata = dict(metadata)
        self._update_camera_timestamp(metadata)
        return result

    def _update_camera_timestamp(self, metadata: dict) -> None:
        """把 PCO 元数据的 timestamp bcd 转成 epoch 秒（相机内部时钟）。"""
        self.last_timestamp_s = None
        self.last_image_counter = None
        ts = metadata.get("timestamp bcd") or {}
        if not ts:
            return
        try:
            import datetime as _dt

            sec = float(ts.get("second", 0.0))
            whole = int(sec)
            micro = int(round((sec - whole) * 1e6))
            stamp = _dt.datetime(
                int(ts.get("year", 1970)),
                int(ts.get("month", 1)),
                int(ts.get("day", 1)),
                int(ts.get("hour", 0)),
                int(ts.get("minute", 0)),
                min(59, whole),
                micro,
            )
            self.last_timestamp_s = stamp.replace(tzinfo=_dt.timezone.utc).timestamp()
            self.last_image_counter = int(ts.get("image counter", 0))
        except Exception:
            self.last_timestamp_s = None

    def flush_image_queue(self) -> bool:
        """Skip completed frames; the next read must wait for a newer frame."""
        self._require_open_camera()
        if self.is_grabbing:
            self._last_image_number = int(self._recording_status()["dwProcImgCount"])
        self._next_release = 0.0
        return True

    def _natural_frame_period(self) -> float:
        """相机自然帧周期（曝光 + 读出），不受软件限帧影响。"""
        camera = self._require_open_camera()
        runtime = camera.sdk.get_coc_runtime()
        period = (
            float(runtime["time second"])
            + float(runtime["time nanosecond"]) * 1e-9
        )
        return max(period, self.get_ex_time() + float(camera.delay_time))

    def get_frame_period(self) -> float:
        """当前生效的帧周期（软件限帧时返回限制后的值）。"""
        natural = self._natural_frame_period()
        if self._sw_frame_period:
            return max(natural, self._sw_frame_period)
        return natural

    def set_frame_period(self, seconds: float) -> float:
        """软件限帧：按任意目标周期放行帧，返回实际生效的周期（秒）。

        pco.panda 固件不支持硬件帧率/延迟命令，这里用软件节拍实现：
        周期可以任意设置，但不能小于相机自然周期（曝光 + 读出）。
        到节拍前多读的帧会被丢弃，实际输出的帧间隔等于设定值。
        """
        camera = self._require_open_camera()
        period = max(1e-3, float(seconds))
        self._requested_frame_period = period
        natural = self._natural_frame_period()
        effective = max(period, natural)  # 不能比相机自然周期更快
        self._sw_natural = natural
        self._sw_frame_period = effective if effective > natural * 1.01 else None
        self._next_release = 0.0
        return effective

    def _refresh_sw_period(self) -> None:
        """ROI/曝光改变导致自然周期变化后，按原目标重新量化软件帧周期。"""
        if getattr(self, "_requested_frame_period", None) is None:
            self._sw_frame_period = None
            return
        try:
            self.set_frame_period(self._requested_frame_period)
        except Exception:
            pass

    def get_bit_depth(self) -> int:
        return int(self._require_open_camera().description["bit resolution"])

    def get_roi_steps(self) -> tuple[int, int]:
        """硬件 ROI 的步长（pco.panda 4.2 为 X=32 px、Y=8 px）。"""
        desc = self._require_open_camera().description
        try:
            step_x, step_y = (int(v) for v in (desc.get("roi steps") or (1, 1)))
            return max(1, step_x), max(1, step_y)
        except (TypeError, ValueError):
            return 1, 1

    def set_roi(
        self,
        width: int,
        height: int,
        offset_x: int = 0,
        offset_y: int = 0,
    ) -> dict:
        """设置传感器硬件 ROI（真正缩小读出区域，可显著提高帧率）。

        offset_x/offset_y 是相对全幅中心的像元偏移；PCO 对 ROI 有步长要求
        （panda 为 x 8 px、y 2 px），这里先按步长对齐再下发，避免固件报
        “ROI setting is wrong”。返回实际生效的
        ``{"x0", "y0", "width", "height", "offset_x", "offset_y"}``。
        """
        camera = self._require_open_camera()
        desc = camera.description
        full_w = int(desc["max width"])
        full_h = int(desc["max height"])
        try:
            step_x, step_y = (int(v) for v in (desc.get("roi steps") or (1, 1)))
        except (TypeError, ValueError):
            step_x = step_y = 1
        step_x = max(1, step_x)
        step_y = max(1, step_y)
        min_w = max(1, int(desc.get("min width") or 1))
        min_h = max(1, int(desc.get("min height") or 1))

        def floor_to(value: int, step: int) -> int:
            return int(value) // step * step

        def ceil_to(value: int, step: int) -> int:
            return -(-int(value) // step) * step

        width = max(1, min(int(width), full_w))
        height = max(1, min(int(height), full_h))
        width = floor_to(width, step_x) if width >= min_w else ceil_to(min_w, step_x)
        height = floor_to(height, step_y) if height >= min_h else ceil_to(min_h, step_y)
        width = max(step_x, min(width, floor_to(full_w, step_x)))
        height = max(step_y, min(height, floor_to(full_h, step_y)))

        x0 = (full_w - width) // 2 + int(offset_x)
        y0 = (full_h - height) // 2 + int(offset_y)
        x0 = max(0, min(x0, full_w - width))
        y0 = max(0, min(y0, full_h - height))
        x0 = floor_to(x0, step_x)
        y0 = floor_to(y0, step_y)

        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        previous = camera.sdk.get_roi()
        failure = None
        try:
            # PCO 的 ROI 坐标是 1 起、包含端点
            camera.configuration = {
                "roi": (x0 + 1, y0 + 1, x0 + width, y0 + height)
            }
        except Exception as exc:
            failure = exc
            # 固件可能只应用了一半，尽量恢复到修改前的 ROI
            try:
                camera.configuration = {
                    "roi": (
                        previous["x0"],
                        previous["y0"],
                        previous["x1"],
                        previous["y1"],
                    )
                }
            except Exception:
                pass
        finally:
            if was_grabbing:
                try:
                    self.start_acquisition()
                except Exception:
                    pass
        if failure is not None:
            raise failure

        roi = camera.sdk.get_roi()
        actual_w = int(roi["x1"]) - int(roi["x0"]) + 1
        actual_h = int(roi["y1"]) - int(roi["y0"]) + 1
        actual_x0 = int(roi["x0"]) - 1
        actual_y0 = int(roi["y0"]) - 1
        # ROI 改变会改变自然帧周期，软件限帧按原目标重新量化
        self._refresh_sw_period()
        return {
            "x0": actual_x0,
            "y0": actual_y0,
            "width": actual_w,
            "height": actual_h,
            "offset_x": actual_x0 - (full_w - actual_w) // 2,
            "offset_y": actual_y0 - (full_h - actual_h) // 2,
        }

    def snap(self) -> np.ndarray:
        """Acquire a fresh image and restore the prior streaming state."""
        self._require_open_camera()
        was_grabbing = self.is_grabbing
        self.stop_acquisition()
        try:
            self.start_acquisition()
            if self._trigger_mode == "software":
                self.trigger()
            return self.read_newest_image()
        finally:
            self.stop_acquisition()
            if was_grabbing:
                self.start_acquisition()

    def close(self) -> None:
        camera = self.cam
        if camera is None:
            return
        try:
            self.stop_acquisition()
        finally:
            try:
                camera.close()
            finally:
                self.cam = None
                self.is_open = False
                self.is_grabbing = False

    def __enter__(self) -> "PCOCamera":
        self._require_open_camera()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()
