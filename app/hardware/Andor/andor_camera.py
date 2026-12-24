"""Adapt the Andor SDK3 runtime (``atcore.dll``) to the project Camera API.

The Zyla/sCMOS family is exposed through Andor's feature interface
(``AT_GetInt``/``AT_SetEnumString``/``AT_QueueBuffer``/``AT_WaitBuffer``).
Defaults required by the optical setup are applied on open:

* electronic shutter in ``Global`` mode (全局曝光/全局快门);
* ``Mono16`` pixel encoding, i.e. the camera's 16-bit dynamic-range readout.

Notes
-----
* ``atcore.dll`` locates its device plugins (``atdevregcam.dll`` and the USB
  transport) through the process DLL search path.  The SDK directory is
  therefore prepended to ``PATH`` before the library is loaded; without it
  ``DeviceCount`` reports 0 even though the camera is connected.
* The SDK is loaded lazily in ``__init__``; importing this module never
  touches the hardware.
* Only one process can own the camera.  Close SOLIS (or any Andor program)
  before opening the device here, otherwise ``AT_Open`` returns error 38.
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import string
import time
from pathlib import Path
from typing import Any

import numpy as np

from camera import Camera
import pixel_size_table

AT_SUCCESS = 0
AT_ERR_TIMEDOUT = 13
AT_ERR_DEVICEINUSE = 38
AT_HANDLE_SYSTEM = 1

_DLL_HANDLES: list[Any] = []


class AndorSdkError(RuntimeError):
    """SDK 调用的失败结果，保留原始错误码以便按错误类型重试。"""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = int(code)


class AndorStreamTimeout(TimeoutError):
    """验证模式下的取流超时；必须停止而不是自动重启采集。"""

    def __init__(
        self,
        message: str,
        *,
        frame_index: int | None = None,
        last_frame_index: int | None = None,
        timeout_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.frame_index = frame_index
        self.last_frame_index = last_frame_index
        self.timeout_s = timeout_s


# ---------------------------------------------------------------------------
# SDK discovery
# ---------------------------------------------------------------------------
def _registry_install_locations() -> list[Path]:
    """Return Andor install directories from the Add/Remove Programs entries."""
    try:
        import winreg
    except ImportError:  # pragma: no cover - Windows only module
        return []

    locations: list[Path] = []
    uninstall_roots = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for subkey in uninstall_roots:
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey)
        except OSError:
            continue
        try:
            for index in range(winreg.QueryInfoKey(root)[0]):
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(root, name) as entry:
                        try:
                            display = winreg.QueryValueEx(entry, "DisplayName")[0]
                        except OSError:
                            continue
                        if "Andor" not in str(display):
                            continue
                        try:
                            location = winreg.QueryValueEx(entry, "InstallLocation")[0]
                        except OSError:
                            continue
                        if location:
                            locations.append(Path(location))
                except OSError:
                    continue
        finally:
            root.Close()

    # Prefer the standalone SDK over the SOLIS bundled runtime.
    def sort_key(path: Path) -> tuple[int, str]:
        name = str(path).lower()
        return (0 if "sdk3" in name else 1, name)

    unique: dict[str, Path] = {}
    for path in locations:
        unique.setdefault(str(path).lower(), path)
    return sorted(unique.values(), key=sort_key)


def _drive_roots() -> list[Path]:
    """Return fixed-disk roots so a non-default SDK install can be found."""
    roots: list[Path] = []
    get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
    get_drive_type.argtypes = [ctypes.c_wchar_p]
    get_drive_type.restype = ctypes.c_uint
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        try:
            if root.exists() and get_drive_type(str(root)) == 3:  # DRIVE_FIXED
                roots.append(root)
        except OSError:
            continue
    return roots


def _find_sdk_directory(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Locate the folder that contains ``atcore.dll``."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    for variable in ("ANDOR_SDK3_DIR", "ANDOR_SDK3_HOME", "ANDOR_SDK_HOME"):
        value = os.environ.get(variable)
        if value:
            candidates.append(Path(value))
    candidates.extend(_registry_install_locations())
    for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
        candidates.append(Path(base) / "Andor SDK3")
        candidates.append(Path(base) / "Andor SOLIS")
    for root in _drive_roots():
        candidates.append(root / "Andor SDK3")
        candidates.append(root / "Andor SOLIS")

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        if (candidate / "atcore.dll").is_file():
            return candidate
    raise RuntimeError(
        "未找到 Andor SDK3 运行库 atcore.dll。请安装 Andor SDK3 或 SOLIS，"
        "并通过参数 sdk_dir 或环境变量 ANDOR_SDK3_DIR 指定安装目录。"
    )


def _load_backend(sdk_dir: str | os.PathLike[str] | None = None) -> tuple[Any, Path]:
    """Load ``atcore.dll`` with its plugin directory on the DLL search path."""
    directory = _find_sdk_directory(sdk_dir)
    directory_text = str(directory)

    path_items = os.environ.get("PATH", "").split(os.pathsep)
    if directory_text not in path_items:
        os.environ["PATH"] = directory_text + os.pathsep + os.environ.get("PATH", "")

    if os.name == "nt" and hasattr(os, "add_dll_directory"):
        try:
            # The handle must stay alive, otherwise the entry is removed.
            _DLL_HANDLES.append(os.add_dll_directory(directory_text))
        except OSError:
            pass

    try:
        at = ctypes.WinDLL(str(directory / "atcore.dll"))
    except OSError as exc:  # pragma: no cover - depends on installed runtime
        raise RuntimeError(
            f"Andor SDK3 运行库加载失败（{directory}）：{exc}。"
            "请确认安装的是 64 位 SDK，并尝试重新安装驱动。"
        ) from exc

    at.AT_InitialiseLibrary.restype = ctypes.c_int
    at.AT_FinaliseLibrary.restype = ctypes.c_int
    at.AT_Open.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    at.AT_Open.restype = ctypes.c_int
    at.AT_Close.argtypes = [ctypes.c_int]
    at.AT_Close.restype = ctypes.c_int

    at.AT_GetInt.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_longlong)]
    at.AT_GetInt.restype = ctypes.c_int
    at.AT_SetInt.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.c_longlong]
    at.AT_SetInt.restype = ctypes.c_int

    at.AT_GetFloat.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_double)]
    at.AT_GetFloat.restype = ctypes.c_int
    at.AT_SetFloat.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.c_double]
    at.AT_SetFloat.restype = ctypes.c_int

    at.AT_GetBool.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    at.AT_GetBool.restype = ctypes.c_int
    at.AT_SetBool.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.c_int]
    at.AT_SetBool.restype = ctypes.c_int

    at.AT_GetString.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
    at.AT_GetString.restype = ctypes.c_int

    at.AT_IsImplemented.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    at.AT_IsImplemented.restype = ctypes.c_int

    at.AT_GetEnumCount.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    at.AT_GetEnumCount.restype = ctypes.c_int
    at.AT_GetEnumIndex.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    at.AT_GetEnumIndex.restype = ctypes.c_int
    at.AT_GetEnumStringByIndex.argtypes = [
        ctypes.c_int,
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_wchar_p,
        ctypes.c_int,
    ]
    at.AT_GetEnumStringByIndex.restype = ctypes.c_int
    at.AT_SetEnumString.argtypes = [ctypes.c_int, ctypes.c_wchar_p, ctypes.c_wchar_p]
    at.AT_SetEnumString.restype = ctypes.c_int

    at.AT_Command.argtypes = [ctypes.c_int, ctypes.c_wchar_p]
    at.AT_Command.restype = ctypes.c_int

    at.AT_QueueBuffer.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int]
    at.AT_QueueBuffer.restype = ctypes.c_int
    at.AT_WaitBuffer.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
    ]
    at.AT_WaitBuffer.restype = ctypes.c_int
    at.AT_Flush.argtypes = [ctypes.c_int]
    at.AT_Flush.restype = ctypes.c_int

    return at, directory


class AndorCamera(Camera):
    """Andor sCMOS (SDK3) adapter with continuous and software-trigger modes.

    ``set_ex_time`` expects seconds, like the rest of the application.  All SDK
    calls must be serialized by the caller (the GUI uses ``camera_lock``).
    """

    supports_software_trigger = True
    read_waits_for_new_frame = True
    trigger_mode_settle_s = 0.3
    # 像元不再写死：打开后按 CameraModel 查 pixel_sizes.json（见 _resolve_pixel_size）
    pixel_size_um: float | None = None

    def __init__(
        self,
        serial_number: str | None = None,
        sdk_dir: str | os.PathLike[str] | None = None,
        exposure_s: float = 0.01,
        frame_timeout_s: float = 0.8,
        buffer_count: int = 8,
        cooling: bool = True,
        continuous_fps: float = 25.0,
        allow_simulated: bool = False,
    ) -> None:
        super().__init__()
        if not math.isfinite(exposure_s) or exposure_s <= 0:
            raise ValueError("exposure_s 必须为有限正数")
        if not math.isfinite(frame_timeout_s) or frame_timeout_s <= 0:
            raise ValueError("frame_timeout_s 必须为有限正数")
        if isinstance(buffer_count, bool) or not isinstance(buffer_count, int) or buffer_count < 1:
            raise ValueError("buffer_count 必须是正整数")
        if not math.isfinite(continuous_fps) or continuous_fps < 0:
            raise ValueError("continuous_fps 必须是非负有限数（0 表示不限制）")

        self.serial_number: str | None = None
        # 相机标识（SDK3 只读字符串特性；不同机型实现度不同，读不到就留空）
        self.camera_model = ""
        self.camera_name = ""
        self.camera_family = ""
        self.firmware_version = ""
        # 像元（µm）：由型号表解析；未知型号保持 None，等界面询问后 set_pixel_size_um
        self.pixel_size_um: float | None = None
        self.pixel_size_source = "未知型号"
        self.pixel_size_key = ""
        self.is_open = False
        self.is_grabbing = False
        self._trigger_mode = "continuous"
        self._frame_timeout_s = float(frame_timeout_s)
        self._buffer_count = int(buffer_count)
        self._exposure_s = float(exposure_s)
        self._continuous_fps = float(continuous_fps)
        self._user_frame_period: float | None = None
        self.allow_simulated = bool(allow_simulated)
        self._handle: ctypes.c_int | None = None
        self._buffers: list[Any] = []
        self._width = 0
        self._height = 0
        self._sensor_width = 0
        self._sensor_height = 0
        self._stride = 0
        self._buffer_size = 0
        self._library_ready = False
        self._shutter_mode = ""
        self._preamp_mode = ""
        self._readout_rate = ""
        self._readout_mode = ""
        # SDk3 timestamp metadata (off by default; old mode remains default).
        self._metadata_enabled = False
        self._timing_hz: float | None = None
        self._timing_exposure: float | None = None
        self._timing_period: float | None = None
        self.last_timing: dict | None = None
        self.last_timestamp_s: float | None = None
        self._received = 0
        self._segment = -1
        self._prev_ticks: int | None = None
        self._wait_host_ns: int | None = None
        self.timing_log: list[dict] = []
        # Opt-in verification mode: fail the capture on a stream timeout
        # instead of the preview-friendly automatic acquisition restart.
        self._verification_fail_fast = False
        self.stream_events: list[dict[str, Any]] = []

        self._at, self._sdk_dir = _load_backend(sdk_dir)
        self._initialise_library()
        started = time.perf_counter()
        try:
            index, handle = self._select_camera(serial_number)
            self._open(index, handle)
            self._read_identity()
            self._resolve_pixel_size()
            self._apply_defaults(cooling)
        except Exception:
            self._shutdown()
            raise
        connect_seconds = time.perf_counter() - started

        print(
            f"Andor 相机已初始化 ({self.model_label}, SN: {self.serial_number}, "
            f"{self._width}x{self._height}, 快门: {self._shutter_mode or '未知'}, "
            f"位深: {self.get_bit_depth()}bit, 连接耗时 {connect_seconds:.1f}s, "
            f"SDK: {self._sdk_dir})"
        )

    @property
    def model_label(self) -> str:
        """型号标识：优先 CameraModel（如 ZYLA-5.5-USB3），退回 CameraName/Andor。"""
        return self.camera_model or self.camera_name or "Andor"

    def _read_identity(self) -> None:
        """读取型号/名称/家族/固件等只读标识，读不到的项保持空串。"""
        for attr, feature in (
            ("camera_model", "CameraModel"),
            ("camera_name", "CameraName"),
            ("camera_family", "CameraFamily"),
            ("firmware_version", "FirmwareVersion"),
        ):
            try:
                setattr(self, attr, self._get_string(feature))
            except Exception:  # 该机型未实现该特性
                continue

    def _resolve_pixel_size(self) -> None:
        """按型号查 pixel_sizes.json；查不到就留空，由界面询问后写回。"""
        key = self.camera_model or self.camera_name
        self.pixel_size_key = key or ""
        hit = pixel_size_table.lookup(key) if key else None
        if hit is None:
            self.pixel_size_um = None
            self.pixel_size_source = "未知型号"
            return
        um, matched = hit
        self.pixel_size_um = um
        self.pixel_size_source = f"型号表({matched})"

    def set_pixel_size_um(self, um: float, remember: bool = True) -> None:
        """手动指定像元（µm）；remember=True 时按型号写回像元表，下次自动匹配。"""
        um = float(um)
        if not math.isfinite(um) or not 0.01 <= um <= 1000:
            raise ValueError(f"像元大小超出范围（0.01–1000 µm）: {um}")
        self.pixel_size_um = um
        self.pixel_size_source = "手动"
        key = self.pixel_size_key or self.camera_model or self.camera_name
        if remember and key:
            path = pixel_size_table.remember(key, um)
            self.pixel_size_source = f"手动(已写入 {path.name})"

    def info(self) -> dict:
        """型号/序列号/传感器/位深/读出等，便于日志与现场排查。"""
        info: dict[str, Any] = {
            "model": self.model_label,
            "serial": self.serial_number,
            "sensor": f"{self._sensor_width or self._width}x"
                      f"{self._sensor_height or self._height}",
            "width": int(self._sensor_width or self._width),
            "height": int(self._sensor_height or self._height),
            "pixel_um": self.pixel_size_um,
            "pixel_source": self.pixel_size_source,
            "bit_depth": self.get_bit_depth(),
            "shutter": self._shutter_mode,
            "firmware": self.firmware_version,
        }
        for feature in ("SimplePreAmpGainControl", "PixelReadoutRate"):
            try:
                if self._is_implemented(feature):
                    info[feature] = self._enum_current(feature)
            except Exception:
                continue
        return info

    def metadata_info(self) -> dict:
        """Read back metadata/timing configuration without changing hardware."""
        info = {
            "metadata_enabled": bool(self._metadata_enabled),
            "metadata_timestamp": False,
            "timestamp_clock_frequency_hz": self._timing_hz,
            "exposure_time_actual_s": self._timing_exposure,
            "frame_period_actual_s": self._timing_period,
            "width": self._width,
            "height": self._height,
            "stride": self._stride,
            "image_payload_bytes": self._stride * self._height,
            "buffer_size_bytes": self._buffer_size,
            "metadata_bytes": max(0, self._buffer_size - self._stride * self._height),
            "segment": self._segment,
            "last_timing": dict(self.last_timing) if self.last_timing else None,
        }
        for key, getter in (
            ("metadata_enabled_readback", lambda: self._get_bool("MetadataEnable")),
            ("metadata_timestamp_readback", lambda: self._get_bool("MetadataTimestamp")),
            ("timestamp_clock_frequency_readback", lambda: self._get_int("TimestampClockFrequency")),
            ("exposure_time_readback_s", lambda: self._get_float("ExposureTime")),
            ("frame_rate_readback", lambda: self._get_float("FrameRate")),
            ("image_size_bytes_readback", lambda: self._get_int("ImageSizeBytes")),
        ):
            try:
                info[key] = getter()
            except Exception as exc:
                info[key] = None
                info.setdefault("readback_errors", {})[key] = str(exc)
        for key, feature in (
            ("pixel_encoding", "PixelEncoding"),
            ("trigger_mode", "TriggerMode"),
            ("cycle_mode", "CycleMode"),
            ("readout_rate", "PixelReadoutRate"),
        ):
            try:
                info[key] = self._enum_current(feature)
            except Exception:
                pass
        info["software_metadata_mode"] = "sdk3_metadata_timestamp" if self._metadata_enabled else "legacy_no_metadata"
        return info

    def set_metadata_enabled(self, enabled: bool, timestamp: bool = True) -> dict:
        """Enable SDK3 per-frame metadata (requires a stop/set/restart cycle).

        Raises on any unsupported feature or failed readback; never silently
        downgrades to the legacy image layout.
        """
        wanted = bool(enabled)
        if wanted and not (self._is_implemented("MetadataEnable") and self._is_implemented("MetadataTimestamp")):
            raise RuntimeError("Andor SDK/相机不支持 MetadataEnable/MetadataTimestamp")
        was_grabbing = bool(self.is_grabbing)
        if was_grabbing:
            self._stop_quietly()
        try:
            if wanted:
                self._set_bool("MetadataEnable", True)
                self._set_bool("MetadataTimestamp", True)
                if not self._get_bool("MetadataEnable"):
                    raise RuntimeError("MetadataEnable 回读为 False")
                if not self._get_bool("MetadataTimestamp"):
                    raise RuntimeError("MetadataTimestamp 回读为 False")
                hz = self._get_int("TimestampClockFrequency")
                if hz <= 0:
                    raise RuntimeError(f"TimestampClockFrequency 无效: {hz}")
                self._metadata_enabled = True
                self._timing_hz = float(hz)
                self._timing_exposure = self._get_float("ExposureTime")
                self._timing_period = 1.0 / self._get_float("FrameRate")
                self._received = 0
                self._prev_ticks = None
                self._segment = -1
                self.last_timing = None
                self.timing_log = []
            else:
                self._set_bool("MetadataEnable", False)
                if self._get_bool("MetadataEnable"):
                    raise RuntimeError("MetadataEnable 回读仍为 True")
                self._metadata_enabled = False
                self._timing_hz = None
                self._timing_exposure = None
                self._timing_period = None
                self.last_timing = None
            self._refresh_geometry()
            if self._buffer_size <= 0:
                raise RuntimeError("ImageSizeBytes 无效")
            if wanted and self._buffer_size <= self._stride * self._height:
                raise RuntimeError(
                    "MetadataEnable 已开启但 ImageSizeBytes 未包含元数据；驱动/HW 不支持该模式"
                )
        finally:
            if was_grabbing:
                self.start_acquisition()
        return self.metadata_info()

    def reset_timing_session(self) -> None:
        """Start a new receive numbering segment (call before a scan)."""
        self._received = 0
        self._segment = -1
        self._prev_ticks = None
        self.last_timing = None
        self.last_timestamp_s = None
        self.timing_log = []
        self.stream_events = []

    def set_verification_mode(self, enabled: bool = True) -> None:
        """Enable fail-fast stream verification for field validation.

        The default remains ``False`` so the GUI preview keeps its existing
        automatic timeout recovery.  Validation workflows enable this mode and
        treat any recorded stream event as a failed capture.
        """
        self._verification_fail_fast = bool(enabled)
        if enabled:
            self.stream_events = []

    def _record_stream_event(self, event: str, **fields: Any) -> None:
        events = getattr(self, "stream_events", None)
        if events is None:
            events = []
            self.stream_events = events
        record = {
            "event": str(event),
            "host_perf_counter_ns": time.perf_counter_ns(),
        }
        record.update(fields)
        events.append(record)

    def read_frame_with_timing(self):
        """Read one frame and return (image, timing)."""
        image = self.read_newest_image()
        return image, (dict(self.last_timing) if self.last_timing else None)

    # -- SDK helpers ------------------------------------------------------
    def _check(self, code: int, action: str) -> None:
        if code == AT_SUCCESS:
            return
        if code == AT_ERR_DEVICEINUSE:
            raise AndorSdkError(
                f"{action}失败：相机已被其他程序占用（错误码 38），请先关闭 SOLIS 等 Andor 软件",
                code,
            )
        raise AndorSdkError(f"{action}失败（Andor SDK 错误码 {code}）", code)

    def _initialise_library(self) -> None:
        self._check(self._at.AT_InitialiseLibrary(), "初始化 Andor SDK3")
        self._library_ready = True

    def _require_handle(self) -> ctypes.c_int:
        # ``is_open`` is intentionally not checked: device discovery reads the
        # serial number through a temporary handle before the camera is opened.
        if self._handle is None:
            raise RuntimeError("Andor 相机未打开或已关闭")
        return self._handle

    def _get_bool(self, feature: str) -> bool:
        value = ctypes.c_int()
        self._check(
            self._at.AT_GetBool(self._require_handle(), feature, ctypes.byref(value)),
            f"读取 {feature}",
        )
        return bool(value.value)

    def _set_bool(self, feature: str, value: bool) -> None:
        self._check(
            self._at.AT_SetBool(self._require_handle(), feature, ctypes.c_int(1 if value else 0)),
            f"设置 {feature}",
        )

    def _get_int(self, feature: str) -> int:
        value = ctypes.c_longlong()
        self._check(
            self._at.AT_GetInt(self._require_handle(), feature, ctypes.byref(value)),
            f"读取 {feature}",
        )
        return int(value.value)

    def _get_float(self, feature: str) -> float:
        value = ctypes.c_double()
        self._check(
            self._at.AT_GetFloat(self._require_handle(), feature, ctypes.byref(value)),
            f"读取 {feature}",
        )
        return float(value.value)

    def _set_float(self, feature: str, value: float) -> None:
        self._check(
            self._at.AT_SetFloat(self._require_handle(), feature, ctypes.c_double(value)),
            f"设置 {feature}",
        )

    def _is_implemented(self, feature: str) -> bool:
        flag = ctypes.c_int()
        self._check(
            self._at.AT_IsImplemented(self._require_handle(), feature, ctypes.byref(flag)),
            f"查询 {feature}",
        )
        return bool(flag.value)

    def _enum_options(self, feature: str) -> list[str]:
        handle = self._require_handle()
        count = ctypes.c_int()
        self._check(self._at.AT_GetEnumCount(handle, feature, ctypes.byref(count)), f"枚举 {feature}")
        options: list[str] = []
        for index in range(count.value):
            buffer = ctypes.create_unicode_buffer(128)
            self._check(
                self._at.AT_GetEnumStringByIndex(handle, feature, index, buffer, 128),
                f"枚举 {feature}",
            )
            options.append(buffer.value)
        return options

    def _enum_current(self, feature: str) -> str:
        handle = self._require_handle()
        index = ctypes.c_int()
        self._check(self._at.AT_GetEnumIndex(handle, feature, ctypes.byref(index)), f"读取 {feature}")
        buffer = ctypes.create_unicode_buffer(128)
        self._check(
            self._at.AT_GetEnumStringByIndex(handle, feature, index.value, buffer, 128),
            f"读取 {feature}",
        )
        return buffer.value

    def _set_enum(self, feature: str, value: str) -> None:
        self._check(
            self._at.AT_SetEnumString(self._require_handle(), feature, value),
            f"设置 {feature}={value}",
        )

    def _command(self, command: str) -> None:
        self._check(self._at.AT_Command(self._require_handle(), command), f"执行 {command}")

    def _get_string(self, feature: str) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        self._check(
            self._at.AT_GetString(self._require_handle(), feature, buffer, 256),
            f"读取 {feature}",
        )
        return buffer.value

    # -- device selection / opening ---------------------------------------
    def _select_camera(self, serial_number: str | None) -> tuple[int, ctypes.c_int]:
        """Return ``(index, open_handle)``; the handle is already open.

        ``AT_Open`` costs several seconds on USB3 cameras, so the selected
        device is kept open instead of being closed and reopened.
        """
        count = ctypes.c_longlong()
        code = self._at.AT_GetInt(
            AT_HANDLE_SYSTEM, "DeviceCount", ctypes.byref(count)
        )
        if code == 12:  # AT_ERR_INVALIDHANDLE：本进程 SDK 状态已失效
            # 常见于上一次连接没有正常 AT_Close/Finalise，或连接时相机被
            # 其他进程短暂占用。重新初始化一次 SDK，避免必须重启整个程序。
            try:
                self._at.AT_FinaliseLibrary()
            except Exception:
                pass
            self._library_ready = False
            self._initialise_library()
            code = self._at.AT_GetInt(
                AT_HANDLE_SYSTEM, "DeviceCount", ctypes.byref(count)
            )
        try:
            self._check(code, "查询 Andor 相机数量")
        except AndorSdkError as exc:
            if getattr(exc, "code", None) == 12:
                raise AndorSdkError(
                    "查询 Andor 相机数量失败（SDK 错误码 12：句柄失效）。"
                    "请完全关闭采集程序后重开；若仍失败，再检查 Andor SDK 安装。",
                    12,
                ) from exc
            raise
        if count.value <= 0:
            raise RuntimeError(
                "未发现 Andor 相机。请确认 USB 线已连接、相机已上电，"
                "并检查设备管理器中是否能看到 Andor 设备。"
            )

        wanted = serial_number.strip().lower() if serial_number else None
        found: list[tuple[int, str, str]] = []
        for index in range(count.value):
            handle = ctypes.c_int()
            if self._at.AT_Open(index, ctypes.byref(handle)) != AT_SUCCESS:
                continue
            self._handle = handle
            serial = ""
            family = ""
            try:
                try:
                    serial = self._get_string("SerialNumber")
                except RuntimeError:
                    pass
                try:
                    family = self._get_string("CameraFamily")
                except RuntimeError:
                    pass
            finally:
                self._handle = None
            found.append((index, serial, family))

            # 模拟相机（SFT-####）没有 CameraFamily，默认不打开，避免连到假设备。
            is_simulated = serial.upper().startswith("SFT-") or not family
            if wanted is not None:
                if serial.strip().lower() == wanted:
                    return index, handle
            elif not is_simulated or self.allow_simulated:
                return index, handle

            self._at.AT_Close(handle)

        available = ", ".join(serial or f"#{index}" for index, serial, _ in found)
        if wanted is not None:
            raise ValueError(f"未找到序列号 {serial_number!r} 的 Andor 相机；可用相机: {available}")
        if not found:
            raise RuntimeError("Andor 相机无法打开，请关闭 SOLIS 后重试")
        raise RuntimeError(
            "未发现 Andor 硬件相机"
            f"（SDK 只枚举到模拟相机: {available}）。请检查相机 USB 线、电源和"
            "设备管理器中的 ZYLA 设备，确认连接后重试。"
        )

    def _open(self, index: int, handle: ctypes.c_int | None = None) -> None:
        if handle is None:
            handle = ctypes.c_int()
            self._check(self._at.AT_Open(index, ctypes.byref(handle)), "打开 Andor 相机")
        self._handle = handle
        self.is_open = True
        try:
            serial = self._get_string("SerialNumber")
        except RuntimeError:
            serial = ""
        self.serial_number = serial or None
        self._refresh_geometry()
        self._refresh_sensor_geometry()

    def _refresh_sensor_geometry(self) -> None:
        """记录传感器全幅尺寸，硬件 ROI 的坐标以它为准。"""
        try:
            self._sensor_width = self._get_int("SensorWidth")
            self._sensor_height = self._get_int("SensorHeight")
        except RuntimeError:
            self._sensor_width = self._width
            self._sensor_height = self._height

    def _refresh_geometry(self) -> None:
        self._width = self._get_int("AOIWidth")
        self._height = self._get_int("AOIHeight")
        self._stride = self._get_int("AOIStride")
        base = self._stride * self._height
        try:
            image_size = self._get_int("ImageSizeBytes")
        except Exception:
            image_size = base
        if image_size <= 0 or image_size < base:
            raise RuntimeError(
                f"Andor ImageSizeBytes 异常: {image_size}, stride*height={base}"
            )
        self._buffer_size = int(image_size)

    def get_roi_steps(self) -> tuple[int, int]:
        """Zyla 的 AOI 宽/高按 4 px 对齐。"""
        return 4, 4

    def set_roi(
        self, width: int, height: int, off_x: int = 0, off_y: int = 0
    ) -> dict[str, int]:
        """设置硬件 AOI，偏移相对全幅中心；返回实际 ROI 几何。

        应用层的 ``_apply_hardware_roi`` 用 ``info()['width'/'height']`` 作为
        全幅尺寸，因此这里必须用 SensorWidth/Height，而不是当前 AOI。
        """
        self._require_handle()
        full_w = int(self._sensor_width or self._width)
        full_h = int(self._sensor_height or self._height)
        if full_w <= 0 or full_h <= 0:
            raise RuntimeError("Andor 传感器尺寸无效，无法设置硬件 ROI")
        step_x, step_y = self.get_roi_steps()
        width = max(step_x, min(int(width), full_w))
        height = max(step_y, min(int(height), full_h))
        width = max(step_x, (width // step_x) * step_x)
        height = max(step_y, (height // step_y) * step_y)
        left = full_w // 2 + int(off_x) - width // 2 + 1  # AOILeft 1-based
        top = full_h // 2 + int(off_y) - height // 2 + 1
        left = max(1, min(left, full_w - width + 1))
        top = max(1, min(top, full_h - height + 1))

        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            for name, value in (
                ("AOIWidth", width), ("AOIHeight", height),
                ("AOILeft", left), ("AOITop", top),
            ):
                self._check(
                    self._at.AT_SetInt(self._handle, name, value),
                    f"设置 Andor {name}",
                )
            self._refresh_geometry()
        finally:
            if was_grabbing:
                self.start_acquisition()
        return {
            "width": int(self._width),
            "height": int(self._height),
            "x0": int(left - 1),
            "y0": int(top - 1),
        }

    def _apply_defaults(self, cooling: bool) -> None:
        """Global shutter + 16-bit readout (Zyla dual-gain mode), continuous."""
        if self._is_implemented("ElectronicShutteringMode"):
            options = self._enum_options("ElectronicShutteringMode")
            if "Global" in options:
                self._set_enum("ElectronicShutteringMode", "Global")
                self._shutter_mode = self._enum_current("ElectronicShutteringMode")
            else:
                print(
                    "警告：Andor 相机当前不可用全局曝光（可用模式: "
                    f"{options}），可能处于 12-bit/高速读出模式。"
                )
                self._shutter_mode = self._enum_current("ElectronicShutteringMode")

        # 切换快门会重配传感器，位深/编码要放在后面设置。
        depth = self._apply_readout_mode()

        if self._is_implemented("CycleMode"):
            self._set_enum("CycleMode", "Continuous")
        if self._is_implemented("TriggerMode"):
            self._set_enum("TriggerMode", "Internal")

        if cooling and self._is_implemented("SensorCooling"):
            try:
                self._at.AT_SetBool(self._require_handle(), "SensorCooling", 1)
            except Exception as exc:  # cooling is optional, never fatal
                print(f"Andor 开启制冷失败（可忽略）：{exc}")

        if depth != 16:
            mode = getattr(self, "_preamp_mode", None) or "相机未提供 16-bit 档"
            print(f"警告：Andor 当前位深为 {depth}bit，未能切换到 16bit（{mode}）")
        # 旧模式默认：显式关闭元数据，避免上一个程序留下 MetadataEnable=1
        # 导致旧 _decode 把元数据尾部当图像。若开启新时序模式，扫描前再启用。
        if self._is_implemented("MetadataEnable"):
            self._set_bool("MetadataEnable", False)
            if self._get_bool("MetadataEnable"):
                raise RuntimeError("无法将 MetadataEnable 回读为 False，旧模式不安全")
            self._metadata_enabled = False
            self._refresh_geometry()
        self.set_ex_time(self._exposure_s)

    def _apply_readout_mode(self) -> int:
        """Select the 16-bit readout mode and Mono16 encoding.

        Zyla/sCMOS 的 12-bit / 16-bit 是增益档，由 ``SimplePreAmpGainControl``
        选择；只设 ``PixelEncoding=Mono16`` 只是换数据容器，ADC 仍是 12 bit
        （``BitDepth`` 回读 12）。16-bit 档名形如
        ``16-bit (low noise & high well capacity)``，选中后 SDK 会自动把
        ``PixelEncoding`` 切到 Mono16。返回最终位深。
        """
        if self._is_implemented("SimplePreAmpGainControl"):
            options = self._enum_options("SimplePreAmpGainControl")
            target = next(
                (opt for opt in options if opt.strip().lower().startswith("16")), None
            )
            if target is not None:
                try:
                    self._set_enum("SimplePreAmpGainControl", target)
                    self._preamp_mode = target
                except RuntimeError as exc:
                    print(f"警告：Andor 切到 16-bit 档失败，保持当前档位：{exc}")
            else:
                print("提示：Andor 相机没有 16-bit 增益档，可选档位: " + "、".join(options))

        if self._is_implemented("PixelEncoding"):
            options = self._enum_options("PixelEncoding")
            if "Mono16" in options:
                try:
                    self._set_enum("PixelEncoding", "Mono16")
                except RuntimeError as exc:
                    raise RuntimeError(
                        "Andor 相机无法切换到 16-bit（Mono16）：相机可能处于 "
                        "12-bit/550 MHz 高速读出模式。请在 SOLIS 中把读出模式改回 "
                        "16-bit/280 MHz，或给相机断电重启后重试。"
                    ) from exc
            else:
                raise RuntimeError(f"Andor 相机不支持 Mono16，可用编码: {options}")
        return self.get_bit_depth()

    def _apply_frame_rate_cap(self) -> None:
        """Keep the camera just below the GUI's 30 fps read loop.

        If the camera delivers frames faster than the application consumes
        them, the queued buffers stay full and this SDK eventually stops
        streaming (``AT_WaitBuffer`` then times out).  Capping the frame rate
        with a small margin keeps the queue draining.  A user-requested frame
        period (飞扫页“帧周期”) takes precedence.
        """
        target = self._continuous_fps
        if target <= 0 and self._user_frame_period is None:
            return
        try:
            if self._user_frame_period:
                desired = 1.0 / max(1e-3, self._user_frame_period)
            else:
                desired = target
            if self._exposure_s >= 1.0 / desired:
                return  # 曝光本身已经比目标帧周期长，帧率由曝光决定
            self._set_float("FrameRate", desired)
        except Exception as exc:  # rate capping is an optimisation, never fatal
            print(f"Andor 帧率限制失败（可忽略）：{exc}")

    def set_frame_period(self, seconds: float) -> float:
        """设置帧周期（1/帧率），返回实际生效的周期（秒）。"""
        period = max(0.001, float(seconds))
        self._require_handle()
        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            self._user_frame_period = period
            self._set_float("FrameRate", 1.0 / period)
        finally:
            if was_grabbing:
                self.start_acquisition()
        actual = self.get_frame_period()
        return actual

    # -- Camera API -------------------------------------------------------
    def set_ex_time(self, ex_time: float) -> None:
        exposure = float(ex_time)
        if not math.isfinite(exposure) or exposure <= 0:
            raise ValueError("曝光时间必须为有限正数，单位为秒")

        handle = self._require_handle()
        # The Zyla/SDK3 combination rejects exposure changes while streaming
        # (AT_ERR_OUTOFRANGE), so stop, apply, then restart the acquisition.
        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        code = self._at.AT_SetFloat(handle, "ExposureTime", ctypes.c_double(exposure))
        if code == 6:  # AT_ERR_OUTOFRANGE
            if was_grabbing:
                self.start_acquisition()
            raise ValueError(
                f"曝光时间 {exposure * 1e3:g} ms 超出相机允许范围"
                "（Zyla 全局曝光下最短约 0.01 ms）"
            )
        self._check(code, "设置 ExposureTime")
        self._exposure_s = exposure
        self._apply_frame_rate_cap()
        if was_grabbing:
            self.start_acquisition()

    def get_ex_time(self) -> float:
        return self._get_float("ExposureTime")

    @property
    def trigger_mode(self) -> str:
        """Current trigger mode (``continuous`` or ``software``)."""
        return self._trigger_mode

    def _stop_quietly(self) -> None:
        try:
            self.stop_acquisition()
        except Exception:
            self._flush_quietly()
            self.is_grabbing = False

    def ensure_continuous(self) -> bool:
        """Force continuous streaming, retrying the stop/set/start sequence.

        A scan ends in software-trigger mode.  Occasionally the SDK is still
        busy when the trigger mode is switched back, ``AT_SetEnum`` fails and
        the camera stays in software mode; the live preview then waits for a
        trigger that never comes and the device ends up stuck until it is
        power-cycled.  This helper retries and reports whether streaming was
        really restored.
        """
        for attempt in range(4):
            try:
                self._stop_quietly()
                self._set_enum("TriggerMode", "Internal")
                self._set_enum("CycleMode", "Continuous")
                self._trigger_mode = "continuous"
                self.start_acquisition()
                if self.is_grabbing:
                    return True
            except Exception as exc:
                print(f"Andor 恢复连续采集失败（第 {attempt + 1} 次）: {exc}", flush=True)
                self._flush_quietly()
                self.is_grabbing = False
                time.sleep(0.4)
        return False

    def set_trigger_mode(self, mode: str) -> None:
        """Select continuous streaming or one frame per software trigger."""
        normalized = str(mode).strip().lower()
        if normalized not in {"continuous", "software"}:
            raise ValueError("触发模式仅支持 'continuous' 或 'software'")
        if normalized == self._trigger_mode and self.is_grabbing:
            return

        if normalized == "continuous":
            if not self.ensure_continuous():
                raise RuntimeError("Andor 恢复连续采集失败，请重新打开相机")
            return

        was_grabbing = self.is_grabbing
        self._stop_quietly()
        try:
            self._set_enum("TriggerMode", "Software")
            self._trigger_mode = "software"
        finally:
            if was_grabbing:
                self.start_acquisition()

    def trigger(self) -> None:
        if self._trigger_mode != "software":
            raise RuntimeError("发送软触发前请先调用 set_trigger_mode('software')")
        if not self.is_grabbing:
            self.start_acquisition()
        self._command("SoftwareTrigger")

    def _prepare_buffers(self) -> None:
        """读取当前图像尺寸并按需（重新）分配缓冲区。

        相机刚上电时 AOI/stride 可能短时间无效（例如 stride 为 0），
        此时不能直接提交缓冲，否则 AT_QueueBuffer 返回 15（尺寸无效）。
        """
        if self._metadata_enabled:
            self._segment += 1
            self._prev_ticks = None
            try:
                self._timing_hz = float(self._get_int("TimestampClockFrequency"))
                self._timing_exposure = float(self._get_float("ExposureTime"))
                self._timing_period = 1.0 / float(self._get_float("FrameRate"))
            except Exception:
                pass
        self._refresh_geometry()
        if (
            self._width <= 0
            or self._height <= 0
            or self._stride < self._width * 2
            or self._buffer_size <= 0
        ):
            raise RuntimeError(
                f"Andor 相机图像尺寸异常（{self._width}x{self._height}, "
                f"stride {self._stride}），相机可能刚上电尚未就绪"
            )
        if not self._buffers or len(self._buffers[0]) != self._buffer_size:
            self._buffers = [
                (ctypes.c_ubyte * self._buffer_size)() for _ in range(self._buffer_count)
            ]

    def _flush_quietly(self) -> None:
        try:
            self._at.AT_Flush(self._require_handle())
        except Exception:
            pass

    def start_acquisition(self) -> None:
        if self.is_grabbing:
            return
        self._require_handle()
        self._apply_frame_rate_cap()
        self._set_enum("CycleMode", "Continuous")
        if self._trigger_mode == "software":
            self._set_enum("TriggerMode", "Software")

        # 刚上电的相机可能还没准备好，提交缓冲/启动采集会返回
        # 14（缓冲已满）或 15（尺寸无效）；等待并重新读取尺寸后重试。
        last_error: Exception | None = None
        for attempt in range(6):
            try:
                self._prepare_buffers()
            except RuntimeError as exc:
                last_error = exc
                if attempt == 5:
                    break
                time.sleep(1.0)
                continue

            try:
                for buffer in self._buffers:
                    self._queue(buffer)
                self._command("AcquisitionStart")
            except AndorSdkError as exc:
                last_error = exc
                self._flush_quietly()
                if exc.code not in (14, 15) or attempt == 5:
                    break
                time.sleep(1.0)
                continue

            self.is_grabbing = True
            return

        raise RuntimeError(
            f"Andor 启动采集失败：{last_error}。若相机刚上电，请等待几秒后再点“打开”。"
        ) from last_error

    def stop_acquisition(self) -> None:
        """Stop streaming and discard queued buffers; safe to call repeatedly."""
        if self._handle is None:
            return
        if not self.is_grabbing:
            return
        try:
            self._at.AT_Command(self._handle, "AcquisitionStop")
        finally:
            self._at.AT_Flush(self._handle)
            self.is_grabbing = False

    def stop_acquistion(self) -> None:
        """Compatibility with the original adapter's misspelled method."""
        self.stop_acquisition()

    def _queue(self, buffer: Any) -> None:
        pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        self._check(
            self._at.AT_QueueBuffer(self._require_handle(), pointer, self._buffer_size),
            "向 Andor 相机提交缓冲区",
        )

    def _requeue(self, pointer: Any, size: int) -> None:
        self._check(self._at.AT_QueueBuffer(self._require_handle(), pointer, size), "回收图像缓冲区")

    def _wait_buffer(self, timeout_s: float) -> tuple[Any, int]:
        pointer = ctypes.POINTER(ctypes.c_ubyte)()
        size = ctypes.c_int()
        timeout_ms = int(min(max(timeout_s, 0.0), 600.0) * 1000)
        code = self._at.AT_WaitBuffer(
            self._require_handle(), ctypes.byref(pointer), ctypes.byref(size), timeout_ms
        )
        if code == AT_ERR_TIMEDOUT:
            raise TimeoutError("Andor 等待图像超时")
        self._check(code, "等待 Andor 图像")
        # Record as soon as the SDK returns a filled buffer, before decoding.
        self._wait_host_ns = time.perf_counter_ns()
        return pointer, int(size.value)

    def _read_timeout(self) -> float:
        # Allow the exposure plus readout/transport overhead, but keep the
        # stall-detection window short so a dropped USB stream is recovered
        # quickly instead of freezing the preview for many seconds.
        return max(self._frame_timeout_s, self._exposure_s + 0.5)

    def _decode(self, pointer: Any, size: int) -> np.ndarray:
        if self._metadata_enabled:
            return self._decode_with_metadata(pointer, size)
        self.last_timing = None
        if size < 2 or self._stride <= 0:
            raise RuntimeError("Andor 返回了空图像")
        raw = np.ctypeslib.as_array(pointer, shape=(size,))
        words = raw.view(np.uint16)
        row_length = self._stride // 2
        rows = words.size // row_length
        image = words.reshape(rows, row_length)
        return image[: self._height, : self._width].copy()

    def _decode_with_metadata(self, pointer: Any, size: int) -> np.ndarray:
        from sync.camera_timestamp import CameraFrameLayout, SyncMode, parse_frame

        encoding = self._enum_current("PixelEncoding")
        if encoding != "Mono16":
            raise RuntimeError(f"时间戳模式要求 Mono16，当前 PixelEncoding={encoding}")
        layout = CameraFrameLayout(
            width=self._width,
            height=self._height,
            stride_bytes=self._stride,
            image_size_bytes=self._buffer_size,
            clock_hz=int(self._timing_hz or 0),
            nominal_period_s=float(self._timing_period or 0.0),
            exposure_time_actual_s=float(self._timing_exposure or 0.0),
            pixel_encoding=encoding,
        )
        raw = np.ctypeslib.as_array(pointer, shape=(size,))
        parsed = parse_frame(
            memoryview(raw),
            layout,
            mode=SyncMode.TIMESTAMP,
            frame_index=self._received,
            host_perf_counter_ns=self._wait_host_ns or time.perf_counter_ns(),
            segment=max(0, self._segment),
            copy_image=True,
        )
        tick = int(parsed.timestamp_ticks)
        hz = float(self._timing_hz or 0)
        if hz <= 0:
            raise ValueError("invalid timestamp clock frequency")
        delta_s = ((tick - self._prev_ticks) / hz) if self._prev_ticks is not None else float("nan")
        non_increasing = self._prev_ticks is not None and tick <= self._prev_ticks
        period = self._timing_period or 0.0
        dropped = bool(
            self._prev_ticks is not None
            and (tick < self._prev_ticks or (
                self._trigger_mode == "continuous" and period > 0 and delta_s > 1.5 * period
            ))
        )
        self.last_timing = {
            "frame_index": int(self._received),
            "camera_timestamp_ticks": tick,
            "camera_timestamp_ticks_str": str(tick),
            "camera_timestamp_frequency": hz,
            "camera_timestamp_s": float(tick) / hz,
            "host_perf_counter_ns": int(self._wait_host_ns or time.perf_counter_ns()),
            "exposure_time_actual_s": float(self._timing_exposure or 0.0),
            "frame_interval_s": delta_s,
            "frame_valid": not non_increasing,
            "dropped_frame_flag": dropped,
            "segment": int(self._segment),
            "metadata_cids": sorted(c.cid for c in parsed.metadata.chunks),
            "timestamp_semantics": "unknown_absolute; SDK metadata tick",
        }
        self._prev_ticks = tick
        self._received += 1
        try:
            self.timing_log.append(dict(self.last_timing))
        except AttributeError:
            pass
        image = np.frombuffer(parsed.image, dtype="<u2").reshape(
            self._height, self._stride // 2
        )[:, : self._width].copy()
        return image

    def read_newest_image(self) -> np.ndarray:
        """Wait for the next frame and return it as ``uint16``.

        ``AT_WaitBuffer`` must be called with a real timeout here.  Polling it
        with a zero timeout to skip stale frames stalls the USB DMA after a few
        seconds (the SDK stops delivering frames), so the queue is consumed
        strictly one frame per call.

        The USB3 link occasionally stops delivering frames for a few seconds;
        in continuous mode the acquisition is restarted once automatically so
        the live preview survives such a hiccup.  Field validation can call
        ``set_verification_mode(True)`` to fail fast instead and record the
        event for continuity validation.
        """
        if not self.is_grabbing:
            self.start_acquisition()

        try:
            pointer, size = self._wait_buffer(self._read_timeout())
        except TimeoutError as exc:
            next_index = int(getattr(self, "_received", 0) or 0)
            last_index: int | None = None
            last_timing = getattr(self, "last_timing", None)
            if isinstance(last_timing, dict) and last_timing.get("frame_index") is not None:
                last_index = int(last_timing["frame_index"])
            timeout_s = float(self._read_timeout())
            self._record_stream_event(
                "stream_timeout",
                frame_index=next_index,
                last_frame_index=last_index,
                timeout_s=timeout_s,
                trigger_mode=self._trigger_mode,
                fail_fast=bool(getattr(self, "_verification_fail_fast", False)),
            )
            if getattr(self, "_verification_fail_fast", False):
                raise AndorStreamTimeout(
                    "Andor 取流超时（验证模式停止；"
                    f"下一帧序号 {next_index}，超时 {timeout_s:.3f}s）",
                    frame_index=next_index,
                    last_frame_index=last_index,
                    timeout_s=timeout_s,
                ) from exc
            if self._trigger_mode == "continuous":
                print("Andor 取流超时，正在重启采集...", flush=True)
                self._record_stream_event(
                    "auto_restart",
                    frame_index=next_index,
                    last_frame_index=last_index,
                    reason="stream_timeout",
                )
                if not self.ensure_continuous():
                    raise RuntimeError(
                        "Andor 取流超时且重启采集失败，请重新“打开”相机"
                    )
                try:
                    pointer, size = self._wait_buffer(self._read_timeout())
                except TimeoutError as retry_exc:
                    self._record_stream_event(
                        "stream_timeout",
                        frame_index=next_index,
                        last_frame_index=last_index,
                        timeout_s=timeout_s,
                        trigger_mode=self._trigger_mode,
                        after_restart=True,
                    )
                    raise retry_exc
            else:
                # 软触发帧可能被丢弃（USB 偶发停顿、或触发落在读出期间）。
                # 重启采集会清空队列并重新进入软触发模式，再补发触发。
                print("Andor 软触发帧超时，正在重启采集并补发触发...", flush=True)
                self._record_stream_event(
                    "auto_restart",
                    frame_index=next_index,
                    last_frame_index=last_index,
                    reason="software_retry",
                )
                for attempt in range(2):
                    if attempt:
                        self._record_stream_event(
                            "auto_restart",
                            frame_index=next_index,
                            last_frame_index=last_index,
                            reason="software_retry",
                            attempt=attempt + 1,
                        )
                    self.stop_acquisition()
                    self.start_acquisition()
                    self._command("SoftwareTrigger")
                    try:
                        pointer, size = self._wait_buffer(
                            max(1.5, self._read_timeout())
                        )
                        break
                    except TimeoutError as retry_exc:
                        self._record_stream_event(
                            "stream_timeout",
                            frame_index=next_index,
                            last_frame_index=last_index,
                            timeout_s=timeout_s,
                            trigger_mode=self._trigger_mode,
                            after_restart=True,
                        )
                        if attempt == 1:
                            raise retry_exc
        self.last_timing = None
        try:
            image = self._decode(pointer, size)
            return image
        finally:
            self._requeue(pointer, self._buffer_size)

    def flush_image_queue(self) -> bool:
        """Drop frames captured before the next trigger.

        In software-trigger mode the camera only produces a frame per trigger,
        so nothing is pending.  In continuous mode the acquisition is
        restarted so the next read cannot return a pre-move frame.
        """
        if not self.is_grabbing:
            return True
        if self._trigger_mode == "software":
            return True
        self.stop_acquisition()
        self.start_acquisition()
        return True

    def get_frame_period(self) -> float:
        """Return the current camera frame period in seconds."""
        try:
            frame_rate = self._get_float("FrameRate")
        except RuntimeError:
            frame_rate = 0.0
        if frame_rate > 0:
            return 1.0 / frame_rate
        return max(self.get_ex_time() + 0.005, 0.01)

    def get_max_frame_rate(self) -> float:
        """当前 ROI/曝光/触发模式下相机允许的最高帧率（fps）。"""
        try:
            if not self._is_implemented("FrameRate"):
                return 0.0
            value = ctypes.c_double()
            code = self._at.AT_GetFloatMax(
                self._require_handle(), "FrameRate", ctypes.byref(value)
            )
            if code == 0 and value.value > 0:
                return float(value.value)
        except Exception:
            pass
        return 0.0

    def get_min_frame_period(self) -> float:
        """当前设置下允许的最短帧周期（秒）；未知返回 0。"""
        fps = self.get_max_frame_rate()
        return 1.0 / fps if fps > 0 else 0.0

    def get_bit_depth(self) -> int:
        """Return the active bit depth (16 for ``Mono16``)."""
        try:
            if self._is_implemented("BitDepth"):
                match = re.match(r"\s*(\d+)", self._enum_current("BitDepth"))
                if match:
                    return int(match.group(1))
        except RuntimeError:
            pass
        return 16

    def readout_rates(self) -> list[str]:
        """可选的 PixelReadoutRate 枚举（Zyla 5.5 通常为 560/280/100 MHz）。"""
        if not self._is_implemented("PixelReadoutRate"):
            return []
        try:
            return list(self._enum_options("PixelReadoutRate"))
        except RuntimeError:
            return []

    def get_readout_rate(self) -> str:
        """当前 PixelReadoutRate（相机不支持时返回空串）。"""
        try:
            if self._is_implemented("PixelReadoutRate"):
                self._readout_rate = self._enum_current("PixelReadoutRate")
        except RuntimeError:
            pass
        return self._readout_rate or ""

    def readout_modes(self) -> list[str]:
        """可选的 PixelReadoutRateMapper（Zyla 5.5：560 MHz 最快 / 200 MHz 低噪声）。

        560 MHz 在 SDK 里不是 ``PixelReadoutRate`` 的枚举值，而是这个 mapper；
        只查 ``PixelReadoutRate`` 会看不到 560，这正是之前下拉框缺档的原因。
        """
        if not self._is_implemented("PixelReadoutRateMapper"):
            return []
        try:
            return list(self._enum_options("PixelReadoutRateMapper"))
        except RuntimeError:
            return []

    def get_readout_mode(self) -> str:
        """当前 PixelReadoutRateMapper（不支持时返回空串）。"""
        try:
            if self._is_implemented("PixelReadoutRateMapper"):
                self._readout_mode = self._enum_current("PixelReadoutRateMapper")
        except RuntimeError:
            pass
        return self._readout_mode or ""

    def set_readout_mode(self, mode: str) -> str:
        """切换 560/200 MHz 读出模式（PixelReadoutRateMapper），返回实际模式。"""
        if not self._is_implemented("PixelReadoutRateMapper"):
            raise RuntimeError("当前 Andor 相机不支持 PixelReadoutRateMapper")
        options = self._enum_options("PixelReadoutRateMapper")
        wanted = str(mode or "").strip()
        target = next(
            (opt for opt in options if opt.strip().lower() == wanted.lower()), None
        )
        if target is None:
            digits = "".join(ch for ch in wanted if ch.isdigit())
            target = next(
                (opt for opt in options if digits and digits in opt), None
            )
        if target is None:
            raise RuntimeError(f"不支持的读出模式 {mode}，可选: {options}")

        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            self._set_enum("PixelReadoutRateMapper", target)
            self._readout_mode = self._enum_current("PixelReadoutRateMapper")
            # mapper 会重配传感器：重新尝试 16-bit 档，并同步实际速率
            try:
                self._apply_readout_mode()
            except RuntimeError as exc:
                print(f"提示：读出模式 {self._readout_mode} 下无法保持 16-bit：{exc}")
            self._readout_rate = self.get_readout_rate()
            self.set_ex_time(self._exposure_s)
            self._apply_frame_rate_cap()
        finally:
            if was_grabbing:
                self.start_acquisition()
        return self._readout_mode

    def set_readout_rate(self, rate: str) -> str:
        """切换 PixelReadoutRate，返回实际生效的速率。

        高读出速率下相机可能只允许 12-bit：切换后重新尝试 16-bit 档，
        失败时保持相机当前位深并打印提示，不阻断采集。
        """
        if not self._is_implemented("PixelReadoutRate"):
            raise RuntimeError("当前 Andor 相机不支持切换读出速率")
        options = self._enum_options("PixelReadoutRate")
        wanted = str(rate or "").strip()
        target = next(
            (opt for opt in options if opt.strip().lower() == wanted.lower()), None
        )
        if target is None:
            digits = "".join(ch for ch in wanted if ch.isdigit())
            target = next(
                (opt for opt in options if digits and digits in opt), None
            )
        if target is None:
            raise RuntimeError(f"不支持的读出速率 {rate}，可选: {options}")

        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            self._set_enum("PixelReadoutRate", target)
            self._readout_rate = self._enum_current("PixelReadoutRate")
            try:
                depth = self._apply_readout_mode()
            except RuntimeError as exc:
                print(
                    f"提示：读出速率 {self._readout_rate} 下无法保持 16-bit：{exc}"
                )
                depth = self.get_bit_depth()
            self.set_ex_time(self._exposure_s)
            self._apply_frame_rate_cap()
        finally:
            if was_grabbing:
                self.start_acquisition()
        if depth != 16:
            print(
                f"提示：Andor 读出速率 {self._readout_rate} 下位深为 {depth}bit"
            )
        return self._readout_rate

    def shutter_mode(self) -> str:
        """当前电子快门模式（Global / Rolling），不支持时返回空串。"""
        if not self._is_implemented("ElectronicShutteringMode"):
            return ""
        return self._enum_current("ElectronicShutteringMode")

    def shutter_modes(self) -> list[str]:
        """相机支持的电子快门模式列表。"""
        if not self._is_implemented("ElectronicShutteringMode"):
            return []
        return list(self._enum_options("ElectronicShutteringMode"))

    def set_shutter_mode(self, mode: str) -> str:
        """切换全局/卷帘曝光模式，返回实际生效的模式。"""
        if not self._is_implemented("ElectronicShutteringMode"):
            raise RuntimeError("当前 Andor 相机不支持电子快门模式切换")
        options = self._enum_options("ElectronicShutteringMode")
        wanted = str(mode or "").strip().lower()
        target = next((opt for opt in options if opt.lower() == wanted), None)
        if target is None:
            target = next(
                (opt for opt in options if opt.lower().startswith(wanted)), None
            )
        if target is None:
            raise RuntimeError(f"不支持的快门模式 {mode}，可选: {options}")

        was_grabbing = self.is_grabbing
        if was_grabbing:
            self.stop_acquisition()
        try:
            self._set_enum("ElectronicShutteringMode", target)
            self._shutter_mode = self._enum_current("ElectronicShutteringMode")
            # 切换快门会重配传感器：重新选回 16-bit 档（低噪声、高满阱），
            # 卷帘模式若只允许 12-bit，则保持相机允许的档位。
            self._apply_readout_mode()
        finally:
            if was_grabbing:
                self.start_acquisition()
        self._refresh_geometry()
        return self._shutter_mode

    def readout_info(self) -> dict:
        """当前快门/位深/读出速率等设置，用于日志和界面显示。"""
        info: dict[str, str] = {}
        for feature in (
            "ElectronicShutteringMode",
            "PixelEncoding",
            "BitDepth",
            "PixelReadoutRateMapper",
            "PixelReadoutRate",
            "PixelReadoutSpeed",
            "ReadoutMode",
            "SimplePreAmpGainControl",
            "PreAmpGainControl",
            "SimpleGain",
            "PreAmpGain",
        ):
            try:
                if self._is_implemented(feature):
                    info[feature] = self._enum_current(feature)
            except Exception:
                continue
        return info

    def get_sensor_size(self) -> tuple[int, int]:
        """Return ``(width, height)`` of the active area of interest."""
        return self._width, self._height

    def snap(self) -> np.ndarray:
        """Acquire one fresh image and restore the previous streaming state."""
        was_grabbing = self.is_grabbing
        previous_mode = self._trigger_mode
        if was_grabbing:
            self.stop_acquisition()
        try:
            self._trigger_mode = "software"
            self._set_enum("TriggerMode", "Software")
            self.start_acquisition()
            self.trigger()
            return self.read_newest_image()
        finally:
            self.stop_acquisition()
            self._trigger_mode = previous_mode
            self._set_enum(
                "TriggerMode", "Software" if previous_mode == "software" else "Internal"
            )
            if was_grabbing:
                self.start_acquisition()

    def close(self) -> None:
        """Stop acquisition, close the handle and finalise the SDK."""
        handle, self._handle = self._handle, None
        self.is_open = False
        self.is_grabbing = False
        self._buffers = []
        if handle is None:
            self._shutdown()
            return

        # 先确保采集真正停下，再关句柄；顺序/失败处理不当会让相机停在
        # “忙”状态，之后 AT_Open 一直无响应，只能断电。
        for attempt in range(3):
            try:
                code = self._at.AT_Command(handle, "AcquisitionStop")
            except Exception:
                code = AT_SUCCESS
            if code == AT_SUCCESS:
                break
            time.sleep(0.3)
        try:
            self._at.AT_Flush(handle)
        except Exception:
            pass
        time.sleep(0.2)

        closed = False
        for attempt in range(3):
            try:
                code = self._at.AT_Close(handle)
            except Exception:
                code = AT_SUCCESS
            if code == AT_SUCCESS:
                closed = True
                break
            time.sleep(0.3)
        if closed:
            self._shutdown()
        else:
            # 句柄没关掉时不要 Finalise，否则相机可能停在“忙”状态直到断电
            print("Andor AT_Close 失败：保留 SDK 初始化状态", flush=True)

    def _shutdown(self) -> None:
        if self._library_ready:
            try:
                self._at.AT_FinaliseLibrary()
            except Exception:
                pass
            self._library_ready = False

    def __enter__(self) -> "AndorCamera":
        self._require_handle()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
