"""Zyla/Andor SDK3 相机时间戳解析与离线帧时序检查（不依赖真实相机 SDK）。

依据
----
* 共享交接 ``Zyla_FIRE_validation_R2_20261222_155945``：
  ``完整测试报告.md``、``04_flyscan_configuration/源码与测试配置.md``、
  ``06_acquisition_test_code/flyscan_test/andor_camera.py`` 与
  ``.../compatibility/sdk_check.json`` 中保存的真实 40 字节尾部。
* 实测布局（``MetadataEnable=1``、``MetadataTimestamp=1``、Mono16、
  1024×1024、stride 2048、ImageSizeBytes 2097192、40 MHz）：

  每个元数据块在缓冲区中按如下顺序连续存放（小端）::

      [payload: n-4 字节][CID: uint32][n: uint32]      # 块总长 = n + 4

  ``n`` 包含 4 字节 CID 本身，不包含末尾的 4 字节 ``n`` 字段。
  从缓冲区尾部向前的实测顺序为 CID 7 → CID 1 → CID 0：

  * CID 0：payload 为完整图像载荷（stride × height），``n = 图像字节数 + 4``；
  * CID 1：payload 为 8 字节 uint64 小端原始 tick，``n = 12``；
  * CID 7：8 字节帧信息（本模块只作不透明块保留，不解释字段语义）。

本模块只做离线解析与结构/时序检查，不导入 ctypes、不访问 ``atcore.dll``，
不启动相机、运动或控制器。时间戳物理语义（相对曝光起点还是读出时刻、
与主机时钟的延迟）仍待现场标定；主机 ``perf_counter_ns`` 只作为诊断时间原样
保留，不参与相机 tick 的换算或排序判断。XPS 外部锁存不在本模块范围内。

数据约定
--------
* 原始 tick 始终保存为 Python ``int``（uint64 无损），并可按十进制字符串导出，
  绝不经过 float 往返。
* 帧间隔先在 tick 域做整数差，再除以回读的时钟频率得到秒。
* 丢帧、重复、倒退、频率不一致都是显式标志或带 ``code`` 的异常，不静默降级。
* 典型用法见文件末尾 ``CameraTimestampReader``；低层可单用
  ``parse_frame`` / ``parse_metadata`` / ``FrameTimingMonitor``。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

__all__ = [
    "CID_IMAGE",
    "CID_TIMESTAMP",
    "CID_FRAME_INFO",
    "UINT64_MAX",
    "DEFAULT_MAX_CHUNKS",
    "DEFAULT_DROP_FACTOR",
    "DEFAULT_SHORT_FACTOR",
    "DEFAULT_FRAME_INFO",
    "FLAG_LEGACY",
    "FLAG_MISSING_TIMESTAMP",
    "FLAG_NOMINAL_MISSING",
    "FLAG_CLOCK_FREQUENCY_MISMATCH",
    "FLAG_CLOCK_FREQUENCY_CHANGED",
    "FLAG_DUPLICATE",
    "FLAG_REGRESSED",
    "FLAG_DROPPED",
    "FLAG_SHORT",
    "CameraTimestampError",
    "MetadataFormatError",
    "ConfigurationError",
    "UnsupportedModeError",
    "SyncMode",
    "CameraFrameLayout",
    "MetadataChunk",
    "ParsedMetadata",
    "ParsedFrame",
    "FrameTiming",
    "FrameTimingMonitor",
    "RawFrame",
    "CameraFrameSource",
    "TimedFrame",
    "CameraTimestampReader",
    "build_sdk3_frame",
    "parse_metadata",
    "parse_frame",
    "MockCamera",
]

#: 图像载荷块（payload 即 stride × height 的像素字节）。
CID_IMAGE = 0
#: 64 位原始时间戳块，payload 长 8 字节。
CID_TIMESTAMP = 1
#: 帧信息块；实测 8 字节，本模块不解释。
CID_FRAME_INFO = 7

UINT64_MAX = (1 << 64) - 1
TIMESTAMP_PAYLOAD_BYTES = 8
TIMESTAMP_FIELD_VALUE = TIMESTAMP_PAYLOAD_BYTES + 4  # CID 1 的 n 必须为 12
DEFAULT_MAX_CHUNKS = 64
DEFAULT_DROP_FACTOR = 1.5
DEFAULT_SHORT_FACTOR = 0.5

#: 仅用于复现 R2 实测的 CID 7 8 字节载荷（1024×1024 Mono16 / stride 2048）。
#: 它不参与解析判定；构造其他几何的 Mock 帧时应显式传入匹配的 frame_info。
DEFAULT_FRAME_INFO = bytes.fromhex("0008000004000407")

FLAG_LEGACY = "legacy_no_timestamp"
FLAG_MISSING_TIMESTAMP = "missing_timestamp"
FLAG_NOMINAL_MISSING = "nominal_period_missing"
FLAG_CLOCK_FREQUENCY_MISMATCH = "clock_frequency_mismatch"
FLAG_CLOCK_FREQUENCY_CHANGED = "clock_frequency_changed"
FLAG_DUPLICATE = "duplicate_timestamp"
FLAG_REGRESSED = "clock_regressed"
FLAG_DROPPED = "dropped_frames_suspected"
FLAG_SHORT = "short_interval_suspected"


# ---------------------------------------------------------------------------
# 异常：稳定 code + 可选字节偏移/接收序号
# ---------------------------------------------------------------------------


class CameraTimestampError(ValueError):
    """本模块所有可预期错误的基类。

    ``code`` 为稳定的机器可读原因；``offset`` 为出错块在缓冲区中的起始
    偏移（如可确定）；由 Reader 抛出的错误还会带 ``frame_index``。
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        offset: int | None = None,
    ) -> None:
        self.code = str(code)
        self.offset = offset
        self.frame_index: int | None = None
        text = f"{self.code}: {message}" if message else self.code
        super().__init__(text)


class MetadataFormatError(CameraTimestampError):
    """缓冲区尺寸或 SDK3 元数据块边界/内容损坏。"""


class ConfigurationError(CameraTimestampError):
    """模式、布局、时钟频率或帧周期配置不满足要求。"""


class UnsupportedModeError(CameraTimestampError):
    """不支持或未知的同步模式。"""


# ---------------------------------------------------------------------------
# 基础校验工具
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(value: Any, name: str, code: str, *, minimum: int = 0) -> int:
    if not _is_int(value) or value < minimum:
        raise ConfigurationError(
            code, f"{name} 必须是 >= {minimum} 的整数，实际 {value!r}"
        )
    return int(value)


def _optional_nonneg_int(
    value: Any, name: str, code: str
) -> int | None:
    if value is None:
        return None
    if not _is_int(value) or value < 0:
        raise CameraTimestampError(
            code, f"{name} 必须是非负整数或 None，实际 {value!r}"
        )
    return int(value)


def _validate_uint64(value: Any, name: str, *, code: str) -> int:
    if not _is_int(value) or value < 0 or value > UINT64_MAX:
        raise CameraTimestampError(
            code, f"{name} 必须是 uint64（0..2^64-1），实际 {value!r}"
        )
    return int(value)


def _as_byte_view(buffer: Any) -> memoryview:
    """把 bytes/bytearray/memoryview/连续缓冲转成一维字节 memoryview。"""
    try:
        view = memoryview(buffer)
    except TypeError as exc:
        raise MetadataFormatError(
            "BUFFER_NOT_BYTES",
            "缓冲区必须支持缓冲协议（bytes/bytearray/memoryview）",
        ) from exc
    if not view.c_contiguous:
        raise MetadataFormatError(
            "BUFFER_NOT_CONTIGUOUS", "缓冲区必须是 C 连续内存"
        )
    if view.ndim != 1 or view.format != "B":
        try:
            view = view.cast("B")
        except (TypeError, ValueError) as exc:
            raise MetadataFormatError(
                "BUFFER_NOT_BYTES", "缓冲区无法转为连续字节视图"
            ) from exc
    return view


def _finite_positive(value: Any, name: str, code: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ConfigurationError(
            code, f"{name} 必须是有限正数，实际 {value!r}"
        )
    return float(value)


# ---------------------------------------------------------------------------
# 模式与帧布局
# ---------------------------------------------------------------------------


class SyncMode(str, Enum):
    """同步模式值。

    ``LEGACY = "legacy"`` 为旧模式（MetadataEnable=0，无元数据尾部）；
    ``TIMESTAMP = "camera_timestamp"`` 为仅相机时间戳模式。
    ``"timestamp"`` 作为 TIMESTAMP 的别名接受。
    """

    LEGACY = "legacy"
    TIMESTAMP = "camera_timestamp"

    @classmethod
    def coerce(cls, value: Any) -> "SyncMode":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in {"timestamp", "camera_timestamp"}:
                return cls.TIMESTAMP
            if text == "legacy":
                return cls.LEGACY
        raise UnsupportedModeError(
            "UNSUPPORTED_MODE",
            f"仅支持 'legacy' 或 'camera_timestamp'，实际 {value!r}",
        )


@dataclass(frozen=True)
class CameraFrameLayout:
    """一次连续采集段内相机回读的几何、时钟与曝光参数。

    字段均为采集前由 SDK 回读/确认后的实际值，不内置默认设备参数：

    * ``width`` / ``height``：AOI 宽高（px）；
    * ``stride_bytes``：AOIStride（每行字节数，含行尾 padding）；
    * ``image_size_bytes``：SDK 回读的 ImageSizeBytes（含元数据块）；
    * ``clock_hz``：TimestampClockFrequency（Hz，时间戳模式必需）；
    * ``nominal_period_s``：1 / 回读 FrameRate（秒，时间戳模式做丢帧判断必需）；
    * ``exposure_time_actual_s``：实际曝光（SDK 回读 ExposureTime，秒，可空）。

    图像载荷固定为 ``stride_bytes × height``；元数据字节数为
    ``image_size_bytes - stride_bytes × height``。旧模式下该差值必须为 0。
    """

    width: int
    height: int
    stride_bytes: int
    image_size_bytes: int
    clock_hz: int | None = None
    nominal_period_s: float | None = None
    exposure_time_actual_s: float | None = None
    pixel_encoding: str = "Mono16"

    def __post_init__(self) -> None:
        for name in ("width", "height", "stride_bytes", "image_size_bytes"):
            _require_int(
                getattr(self, name), name, "LAYOUT_INVALID_DIMENSION", minimum=1
            )
        if not isinstance(self.pixel_encoding, str) or not self.pixel_encoding:
            raise ConfigurationError(
                "LAYOUT_INVALID_ENCODING", "pixel_encoding 必须是非空字符串"
            )
        if self.stride_bytes < self.width:
            raise ConfigurationError(
                "LAYOUT_INVALID_STRIDE",
                f"stride_bytes={self.stride_bytes} 小于 width={self.width}",
            )
        if self.pixel_encoding == "Mono16" and (
            self.stride_bytes < self.width * 2 or self.stride_bytes % 2
        ):
            raise ConfigurationError(
                "LAYOUT_INVALID_STRIDE",
                "Mono16 要求 stride_bytes 至少为 2×width 且为偶数，"
                f"实际 width={self.width}, stride={self.stride_bytes}",
            )
        if self.image_size_bytes < self.pixel_payload_bytes:
            raise ConfigurationError(
                "LAYOUT_IMAGE_TOO_SMALL",
                f"ImageSizeBytes={self.image_size_bytes} 小于像素载荷 "
                f"{self.pixel_payload_bytes}",
            )
        if self.clock_hz is not None:
            _require_int(
                self.clock_hz, "clock_hz", "LAYOUT_INVALID_CLOCK", minimum=1
            )
        if self.nominal_period_s is not None:
            object.__setattr__(
                self,
                "nominal_period_s",
                _finite_positive(
                    self.nominal_period_s,
                    "nominal_period_s",
                    "LAYOUT_INVALID_PERIOD",
                ),
            )
        if self.exposure_time_actual_s is not None:
            object.__setattr__(
                self,
                "exposure_time_actual_s",
                _finite_positive(
                    self.exposure_time_actual_s,
                    "exposure_time_actual_s",
                    "LAYOUT_INVALID_EXPOSURE",
                ),
            )

    @property
    def pixel_payload_bytes(self) -> int:
        """像素载荷字节数（stride × height，含行尾 padding）。"""
        return self.stride_bytes * self.height

    @property
    def metadata_bytes(self) -> int:
        """ImageSizeBytes 中超出像素载荷的字节数。"""
        return self.image_size_bytes - self.pixel_payload_bytes

    @property
    def has_metadata_bytes(self) -> bool:
        return self.metadata_bytes > 0


# ---------------------------------------------------------------------------
# SDK3 元数据解析
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetadataChunk:
    """一个已通过边界校验的元数据块（按缓冲区中的位置描述）。

    ``offset`` 是 payload 起始偏移；块头在 ``offset + payload_length`` 处；
    ``length_field`` 即块尾的 ``n``，满足 ``length_field = payload_length + 4``。
    """

    cid: int
    length_field: int
    offset: int
    payload_length: int

    @property
    def header_offset(self) -> int:
        return self.offset + self.payload_length

    @property
    def total_bytes(self) -> int:
        return self.length_field + 4


@dataclass(frozen=True)
class ParsedMetadata:
    """一次尾部扫描结果；``chunks`` 按缓冲区从前到后排列。"""

    chunks: tuple[MetadataChunk, ...]
    timestamp_ticks: int | None
    metadata_tail: bytes
    image_bytes: int
    buffer_size: int
    require_image_chunk: bool = True

    @property
    def metadata_bytes(self) -> int:
        return self.buffer_size - self.image_bytes

    @property
    def timestamp_chunk(self) -> MetadataChunk | None:
        for chunk in self.chunks:
            if chunk.cid == CID_TIMESTAMP:
                return chunk
        return None

    def chunks_for(self, cid: int) -> tuple[MetadataChunk, ...]:
        return tuple(c for c in self.chunks if c.cid == cid)

    def payload_of(
        self,
        chunk: MetadataChunk,
        image: bytes | bytearray | memoryview | None = None,
    ) -> bytes:
        """返回某个块的 payload 副本。

        CID 0 的 payload 是图像本身，只能从调用者提供的 ``image`` 取得；
        其他块位于 ``metadata_tail`` 中。
        """
        if chunk.cid == CID_IMAGE:
            if image is None:
                raise MetadataFormatError(
                    "IMAGE_PAYLOAD_UNAVAILABLE",
                    "CID 0 的 payload 需通过 image 参数提供",
                )
            view = _as_byte_view(image)
            if view.nbytes != chunk.payload_length:
                raise MetadataFormatError(
                    "IMAGE_PAYLOAD_SIZE_MISMATCH",
                    f"image 长度 {view.nbytes} 与 CID 0 的 payload "
                    f"{chunk.payload_length} 不一致",
                )
            return view.tobytes()
        start = chunk.offset - self.image_bytes
        end = start + chunk.payload_length
        if start < 0 or end > len(self.metadata_tail):
            raise MetadataFormatError(
                "CHUNK_OUT_OF_BOUNDS",
                f"块 payload [offset={chunk.offset}, len={chunk.payload_length}] "
                "不在元数据尾区内",
            )
        return self.metadata_tail[start:end]


def parse_metadata(
    buffer: Any,
    *,
    image_bytes: int,
    require_timestamp: bool = True,
    require_image_chunk: bool = True,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> ParsedMetadata:
    """按 SDK3 块格式从缓冲区尾部向前解析变长元数据。

    解析从 ``len(buffer)`` 倒退：每步读取末尾 ``(CID, n)``，校验 ``n >= 4``
    且整块不越过缓冲区起点；非 CID 0 块不得侵入 ``[0, image_bytes)`` 图像区；
    CID 0 必须从偏移 0 起恰好覆盖 ``image_bytes`` 字节。循环在到达
    ``image_bytes``（无图像块）或 0（经 CID 0 覆盖图像）时结束。

    任何越界、长度过小、截断块头、CID 1 长度不为 12、重复 CID 1、缺失必需
    块、超过 ``max_chunks`` 都会抛 :class:`MetadataFormatError`，不返回部分结果。
    未知 CID 的变长块允许存在并原样保留在 ``chunks``/``metadata_tail`` 中。
    """
    if not _is_int(image_bytes) or image_bytes <= 0:
        raise ConfigurationError(
            "INVALID_IMAGE_SIZE", f"image_bytes 必须为正整数，实际 {image_bytes!r}"
        )
    if not _is_int(max_chunks) or max_chunks <= 0:
        raise ConfigurationError(
            "INVALID_MAX_CHUNKS", f"max_chunks 必须为正整数，实际 {max_chunks!r}"
        )
    view = _as_byte_view(buffer)
    total = view.nbytes
    if total < image_bytes:
        raise MetadataFormatError(
            "BUFFER_TOO_SMALL",
            f"缓冲区 {total} 字节小于图像载荷 {image_bytes} 字节",
        )
    if total == image_bytes:
        if require_image_chunk:
            raise MetadataFormatError(
                "MISSING_IMAGE_CHUNK", "缓冲区没有 CID 0 图像块"
            )
        if require_timestamp:
            raise MetadataFormatError(
                "MISSING_TIMESTAMP", "缓冲区没有 CID 1 时间戳块"
            )
        return ParsedMetadata(
            chunks=(),
            timestamp_ticks=None,
            metadata_tail=b"",
            image_bytes=image_bytes,
            buffer_size=total,
            require_image_chunk=require_image_chunk,
        )

    metadata_start = image_bytes
    j = total
    scanned: list[MetadataChunk] = []
    image_chunk: MetadataChunk | None = None
    timestamp_chunk: MetadataChunk | None = None
    timestamp_ticks: int | None = None

    while j > metadata_start:
        if j - metadata_start < 8:
            raise MetadataFormatError(
                "TRUNCATED_CHUNK_HEADER",
                f"元数据区在偏移 {metadata_start} 之后只剩 "
                f"{j - metadata_start} 字节，不足一个块头",
                offset=j - 8,
            )
        header_offset = j - 8
        cid = int.from_bytes(view[header_offset : header_offset + 4], "little")
        n = int.from_bytes(view[header_offset + 4 : j], "little")
        if n < 4:
            raise MetadataFormatError(
                "CHUNK_LENGTH_TOO_SMALL",
                f"CID {cid} 的 n={n} 小于 4（块头偏移 {header_offset}）",
                offset=header_offset,
            )
        total_chunk = n + 4
        data_start = j - total_chunk
        payload_length = n - 4
        if data_start < 0:
            raise MetadataFormatError(
                "CHUNK_OUT_OF_BOUNDS",
                f"CID {cid} 声明块长 {total_chunk} 超过缓冲区剩余 {j} 字节",
                offset=header_offset,
            )
        if cid == CID_IMAGE:
            if image_chunk is not None:
                raise MetadataFormatError(
                    "DUPLICATE_IMAGE_CHUNK",
                    "存在多个 CID 0 图像块",
                    offset=data_start,
                )
            if data_start != 0 or payload_length != image_bytes:
                raise MetadataFormatError(
                    "BAD_IMAGE_CHUNK",
                    f"CID 0 必须从偏移 0 起覆盖 {image_bytes} 字节图像，"
                    f"实际起始偏移 {data_start}、payload {payload_length} 字节",
                    offset=data_start,
                )
        elif data_start < metadata_start:
            if cid == CID_TIMESTAMP:
                raise MetadataFormatError(
                    "TIMESTAMP_OVERLAPS_IMAGE",
                    f"CID 1 块起始偏移 {data_start} 侵入了图像区 "
                    f"[0, {metadata_start})",
                    offset=data_start,
                )
            raise MetadataFormatError(
                "CHUNK_OVERLAPS_IMAGE",
                f"CID {cid} 块起始偏移 {data_start} 侵入了图像区 "
                f"[0, {metadata_start})",
                offset=data_start,
            )
        if len(scanned) >= max_chunks:
            raise MetadataFormatError(
                "TOO_MANY_CHUNKS",
                f"元数据块数量超过上限 {max_chunks}",
                offset=header_offset,
            )
        chunk = MetadataChunk(
            cid=cid,
            length_field=n,
            offset=data_start,
            payload_length=payload_length,
        )
        scanned.append(chunk)

        if cid == CID_TIMESTAMP:
            if n != TIMESTAMP_FIELD_VALUE:
                raise MetadataFormatError(
                    "BAD_TIMESTAMP_LENGTH",
                    f"CID 1 的 n 必须为 {TIMESTAMP_FIELD_VALUE}，实际 {n}",
                    offset=header_offset,
                )
            if timestamp_chunk is not None:
                raise MetadataFormatError(
                    "DUPLICATE_TIMESTAMP",
                    "存在多个 CID 1 时间戳块",
                    offset=data_start,
                )
            timestamp_chunk = chunk
            timestamp_ticks = int.from_bytes(
                view[data_start : data_start + TIMESTAMP_PAYLOAD_BYTES],
                "little",
                signed=False,
            )
        elif cid == CID_IMAGE:
            image_chunk = chunk

        j = data_start
        if j == 0:
            break

    if require_image_chunk and image_chunk is None:
        raise MetadataFormatError(
            "MISSING_IMAGE_CHUNK", "元数据中没有覆盖图像的 CID 0 块"
        )
    if require_timestamp and timestamp_chunk is None:
        raise MetadataFormatError(
            "MISSING_TIMESTAMP", "元数据中没有 CID 1 时间戳块"
        )
    return ParsedMetadata(
        chunks=tuple(reversed(scanned)),
        timestamp_ticks=timestamp_ticks,
        metadata_tail=bytes(view[metadata_start:total]),
        image_bytes=image_bytes,
        buffer_size=total,
        require_image_chunk=require_image_chunk,
    )


# ---------------------------------------------------------------------------
# 单帧解析（模式、复制、主机诊断时间）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedFrame:
    """一帧的解析结果，不依赖 SDK 缓冲区生命周期。"""

    image: bytes | memoryview
    layout: CameraFrameLayout
    mode: SyncMode
    metadata: ParsedMetadata | None
    timestamp_ticks: int | None
    frame_index: int | None = None
    host_perf_counter_ns: int | None = None
    segment: int | None = None

    @property
    def camera_timestamp_ticks(self) -> int | None:
        return self.timestamp_ticks

    @property
    def camera_timestamp_ticks_decimal(self) -> str | None:
        return None if self.timestamp_ticks is None else str(self.timestamp_ticks)

    @property
    def camera_timestamp_frequency(self) -> int | None:
        return self.layout.clock_hz

    @property
    def image_nbytes(self) -> int:
        return self.layout.pixel_payload_bytes

    @property
    def image_is_copied(self) -> bool:
        """``image`` 是否已独立于原始 SDK 缓冲区（真为 bytes 副本）。"""
        return isinstance(self.image, bytes)


def _check_layout_for_mode(
    layout: CameraFrameLayout,
    mode: SyncMode,
    expected_clock_hz: int | None = None,
) -> None:
    if not isinstance(layout, CameraFrameLayout):
        raise ConfigurationError(
            "INVALID_LAYOUT", "layout 必须是 CameraFrameLayout"
        )
    if mode is SyncMode.LEGACY:
        if layout.metadata_bytes != 0:
            raise ConfigurationError(
                "LAYOUT_MODE_MISMATCH",
                "legacy 模式的布局不应包含元数据字节："
                f"ImageSizeBytes={layout.image_size_bytes}, "
                f"像素载荷={layout.pixel_payload_bytes}",
            )
        return
    if layout.clock_hz is None:
        raise ConfigurationError(
            "CLOCK_FREQUENCY_MISSING",
            "时间戳模式必须提供已回读的 TimestampClockFrequency",
        )
    if layout.metadata_bytes <= 0:
        raise MetadataFormatError(
            "METADATA_ABSENT",
            "时间戳模式的 ImageSizeBytes 未包含元数据字节",
        )
    if expected_clock_hz is not None and layout.clock_hz != expected_clock_hz:
        raise ConfigurationError(
            "CLOCK_FREQUENCY_MISMATCH",
            f"回读时钟 {layout.clock_hz} Hz 与期望 {expected_clock_hz} Hz 不一致",
        )


def parse_frame(
    buffer: Any,
    layout: CameraFrameLayout,
    *,
    mode: SyncMode | str = SyncMode.LEGACY,
    frame_index: int | None = None,
    host_perf_counter_ns: int | None = None,
    segment: int | None = None,
    copy_image: bool = True,
    require_image_chunk: bool = True,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> ParsedFrame:
    """解析单帧并校验模式/缓冲区尺寸；默认复制图像载荷。

    默认 ``mode="legacy"``（沿用现有采集行为）；仅相机时间戳模式须显式传
    ``mode="camera_timestamp"``。

    * ``legacy``：要求 ``ImageSizeBytes == stride × height`` 且返回缓冲区长度
      精确等于 ``ImageSizeBytes``；没有 tick。
    * ``camera_timestamp``：要求布局已回读 ``clock_hz`` 且 ``ImageSizeBytes``
      含元数据；返回缓冲区长度必须精确等于 ``ImageSizeBytes``，并解析 CID 1。

    ``copy_image=True``（默认）时返回独立 ``bytes``，可在 SDK 缓冲区归还/复用后
    安全持有；``copy_image=False`` 返回指回原缓冲区的 ``memoryview``，仅适合
    在重新入队前立即消费。``host_perf_counter_ns`` 原样保留，只用于诊断。
    """
    mode_value = SyncMode.coerce(mode)
    if not isinstance(layout, CameraFrameLayout):
        raise ConfigurationError(
            "INVALID_LAYOUT", "layout 必须是 CameraFrameLayout"
        )
    if not isinstance(copy_image, bool):
        raise ConfigurationError(
            "INVALID_ARGUMENT", "copy_image 必须是 bool"
        )
    if not _is_int(max_chunks) or max_chunks <= 0:
        raise ConfigurationError(
            "INVALID_MAX_CHUNKS", f"max_chunks 必须为正整数，实际 {max_chunks!r}"
        )
    frame_index = _optional_nonneg_int(
        frame_index, "frame_index", "INVALID_FRAME_INDEX"
    )
    host_perf_counter_ns = _optional_nonneg_int(
        host_perf_counter_ns,
        "host_perf_counter_ns",
        "INVALID_HOST_TIME",
    )
    segment = _optional_nonneg_int(segment, "segment", "INVALID_SEGMENT")

    _check_layout_for_mode(layout, mode_value)
    view = _as_byte_view(buffer)
    if view.nbytes != layout.image_size_bytes:
        raise MetadataFormatError(
            "BUFFER_SIZE_MISMATCH",
            f"实际返回 {view.nbytes} 字节，与 ImageSizeBytes="
            f"{layout.image_size_bytes} 不一致",
        )

    image_bytes = layout.pixel_payload_bytes
    metadata: ParsedMetadata | None = None
    timestamp_ticks: int | None = None
    if mode_value is SyncMode.LEGACY:
        # _check_layout_for_mode 已保证 image_size_bytes == pixel_payload_bytes
        pass
    else:
        metadata = parse_metadata(
            view,
            image_bytes=image_bytes,
            require_timestamp=True,
            require_image_chunk=require_image_chunk,
            max_chunks=max_chunks,
        )
        timestamp_ticks = metadata.timestamp_ticks
        if timestamp_ticks is None:
            raise MetadataFormatError(
                "MISSING_TIMESTAMP", "CID 1 时间戳解析失败"
            )

    image: bytes | memoryview
    if copy_image:
        image = bytes(view[:image_bytes])
    else:
        image = view[:image_bytes]
    return ParsedFrame(
        image=image,
        layout=layout,
        mode=mode_value,
        metadata=metadata,
        timestamp_ticks=timestamp_ticks,
        frame_index=frame_index,
        host_perf_counter_ns=host_perf_counter_ns,
        segment=segment,
    )


# ---------------------------------------------------------------------------
# 时序检查
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FrameTiming:
    """单帧时序与诊断记录；字段名尽量对齐 R2 数据字典。

    语义说明：

    * ``camera_timestamp_ticks``：原始 uint64 整数；十进制字符串见属性；
    * ``camera_timestamp_s``：``ticks / camera_timestamp_frequency``，是相机
      时钟域的上电相对秒，不是 Unix 时间；
    * ``frame_interval_ticks`` / ``frame_interval_s``：与上一接收帧的差；
      先在 tick 域做整数差再换算，首帧为 ``None``；倒退时保留负值；
    * ``host_perf_counter_ns``：主机在 WaitBuffer 成功返回后记录的诊断时间；
    * ``host_interval_ns``：相邻主机诊断时间之差，仅供诊断，不用于相机时序；
    * ``frame_valid``：布局/时间字段有效且间隔未重复或倒退；legacy 模式下
      无时间戳字段，仅表示图像帧有效（``timestamp_valid=False``）；
    * ``dropped_frame_flag``：间隔超过名义周期 1.5 倍或非递增的可疑标志
      （沿用 R2 数据字典；硬件帧计数不可由本标志替代）；
    * ``duplicate_flag`` / ``clock_regressed_flag`` / ``interval_short_flag`` /
      ``clock_frequency_flag``：更细的显式异常分类；
    * ``flags``：稳定的原因代码元组，例如 ``duplicate_timestamp``。
    """

    frame_index: int
    segment: int | None
    mode: SyncMode
    camera_timestamp_ticks: int | None
    camera_timestamp_frequency: int | None
    camera_timestamp_s: float | None
    frame_interval_ticks: int | None
    frame_interval_s: float | None
    host_perf_counter_ns: int | None
    host_interval_ns: int | None
    exposure_time_actual_s: float | None
    nominal_period_s: float | None
    timestamp_valid: bool
    frame_valid: bool
    dropped_frame_flag: bool
    duplicate_flag: bool
    clock_regressed_flag: bool
    interval_short_flag: bool
    clock_frequency_flag: bool
    flags: tuple[str, ...]

    @property
    def camera_timestamp_ticks_decimal(self) -> str | None:
        return (
            None
            if self.camera_timestamp_ticks is None
            else str(self.camera_timestamp_ticks)
        )

    def to_row(self) -> dict[str, str]:
        """CSV 友好的一行：长整数为十进制字符串，缺失值留空。"""
        return {
            "frame_index": str(self.frame_index),
            "segment": _row_text(self.segment),
            "mode": self.mode.value,
            "camera_timestamp_ticks": _row_text(self.camera_timestamp_ticks),
            "camera_timestamp_frequency": _row_text(
                self.camera_timestamp_frequency
            ),
            "camera_timestamp_s": _row_text(self.camera_timestamp_s),
            "frame_interval_ticks": _row_text(self.frame_interval_ticks),
            "frame_interval_s": _row_text(self.frame_interval_s),
            "host_perf_counter_ns": _row_text(self.host_perf_counter_ns),
            "host_interval_ns": _row_text(self.host_interval_ns),
            "exposure_time_actual_s": _row_text(self.exposure_time_actual_s),
            "nominal_period_s": _row_text(self.nominal_period_s),
            "timestamp_valid": _row_text(self.timestamp_valid),
            "frame_valid": _row_text(self.frame_valid),
            "dropped_frame_flag": _row_text(self.dropped_frame_flag),
            "duplicate_flag": _row_text(self.duplicate_flag),
            "clock_regressed_flag": _row_text(self.clock_regressed_flag),
            "interval_short_flag": _row_text(self.interval_short_flag),
            "clock_frequency_flag": _row_text(self.clock_frequency_flag),
            "flags": ";".join(self.flags),
        }

    def as_dict(self) -> dict[str, Any]:
        """JSON 友好字典；同时给出整数 tick 与其十进制字符串。"""
        return {
            "frame_index": self.frame_index,
            "segment": self.segment,
            "mode": self.mode.value,
            "camera_timestamp_ticks": self.camera_timestamp_ticks,
            "camera_timestamp_ticks_decimal": self.camera_timestamp_ticks_decimal,
            "camera_timestamp_frequency": self.camera_timestamp_frequency,
            "camera_timestamp_s": self.camera_timestamp_s,
            "frame_interval_ticks": self.frame_interval_ticks,
            "frame_interval_s": self.frame_interval_s,
            "host_perf_counter_ns": self.host_perf_counter_ns,
            "host_interval_ns": self.host_interval_ns,
            "exposure_time_actual_s": self.exposure_time_actual_s,
            "nominal_period_s": self.nominal_period_s,
            "timestamp_valid": self.timestamp_valid,
            "frame_valid": self.frame_valid,
            "dropped_frame_flag": self.dropped_frame_flag,
            "duplicate_flag": self.duplicate_flag,
            "clock_regressed_flag": self.clock_regressed_flag,
            "interval_short_flag": self.interval_short_flag,
            "clock_frequency_flag": self.clock_frequency_flag,
            "flags": list(self.flags),
        }


def _row_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return repr(value)
    return str(value)


class FrameTimingMonitor:
    """按接收顺序检查时间戳频率、间隔、丢帧、重复与倒退。

    不缓存图像；只保存上一帧的状态。``begin_segment()`` 会清空上一帧锚点
    （首帧间隔为空），但不重置全局接收序号。跨段/跨模式不会计算间隔。
    """

    def __init__(
        self,
        *,
        expected_clock_hz: int | None = None,
        drop_factor: float = DEFAULT_DROP_FACTOR,
        short_factor: float = DEFAULT_SHORT_FACTOR,
        segment: int = 0,
    ) -> None:
        if expected_clock_hz is not None:
            _require_int(
                expected_clock_hz,
                "expected_clock_hz",
                "INVALID_CLOCK_FREQUENCY",
                minimum=1,
            )
        self._expected_clock_hz = expected_clock_hz
        self._drop_factor = self._check_factor(
            drop_factor, "drop_factor", minimum_open=1.0
        )
        self._short_factor = self._check_factor(
            short_factor, "short_factor", minimum_open=0.0, maximum_open=1.0
        )
        if not _is_int(segment) or segment < 0:
            raise ConfigurationError(
                "INVALID_SEGMENT", f"segment 必须是非负整数，实际 {segment!r}"
            )
        self._segment = int(segment)
        self._next_index = 0
        self._prev_tick: int | None = None
        self._prev_clock_hz: int | None = None
        self._prev_host_ns: int | None = None

    @staticmethod
    def _check_factor(
        value: Any,
        name: str,
        *,
        minimum_open: float,
        maximum_open: float | None = None,
    ) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise ConfigurationError(
                "INVALID_THRESHOLD", f"{name} 必须是有限数，实际 {value!r}"
            )
        amount = float(value)
        if amount <= minimum_open or (
            maximum_open is not None and amount >= maximum_open
        ):
            upper = (
                f"且 < {maximum_open}" if maximum_open is not None else ""
            )
            raise ConfigurationError(
                "INVALID_THRESHOLD",
                f"{name} 必须 > {minimum_open}{upper}，实际 {value!r}",
            )
        return amount

    @property
    def segment(self) -> int:
        return self._segment

    @property
    def expected_clock_hz(self) -> int | None:
        return self._expected_clock_hz

    @property
    def drop_factor(self) -> float:
        return self._drop_factor

    @property
    def short_factor(self) -> float:
        return self._short_factor

    def begin_segment(self, segment: int | None = None) -> int:
        """开始新采集段：清空锚点；不重置接收序号。"""
        if segment is None:
            segment = self._segment + 1
        if not _is_int(segment) or segment < 0:
            raise ConfigurationError(
                "INVALID_SEGMENT", f"segment 必须是非负整数，实际 {segment!r}"
            )
        self._segment = int(segment)
        self._reset_anchors()
        return self._segment

    def _reset_anchors(self) -> None:
        self._prev_tick = None
        self._prev_clock_hz = None
        self._prev_host_ns = None

    def observe(self, parsed: ParsedFrame) -> FrameTiming:
        """消费一帧解析结果并返回带异常标志的时序记录。"""
        if not isinstance(parsed, ParsedFrame):
            raise ConfigurationError(
                "INVALID_FRAME", "observe 需要 ParsedFrame"
            )
        mode = parsed.mode
        if not isinstance(mode, SyncMode):
            mode = SyncMode.coerce(mode)
        layout = parsed.layout
        if not isinstance(layout, CameraFrameLayout):
            raise ConfigurationError(
                "INVALID_LAYOUT", "ParsedFrame.layout 必须是 CameraFrameLayout"
            )
        frame_index = parsed.frame_index
        if frame_index is None:
            frame_index = self._next_index
        elif not _is_int(frame_index) or frame_index < 0:
            raise ConfigurationError(
                "INVALID_FRAME_INDEX",
                f"frame_index 必须是非负整数，实际 {frame_index!r}",
            )
        self._next_index = int(frame_index) + 1
        segment = parsed.segment
        if segment is None:
            segment = self._segment
        else:
            if not _is_int(segment) or segment < 0:
                raise ConfigurationError(
                    "INVALID_SEGMENT",
                    f"segment 必须是非负整数，实际 {segment!r}",
                )
            segment = int(segment)
            if segment != self._segment:
                # 调用者直接改了段号：清锚点，避免跨段算间隔。
                self._segment = segment
                self._reset_anchors()
        host = parsed.host_perf_counter_ns
        if host is not None and (not _is_int(host) or host < 0):
            raise CameraTimestampError(
                "INVALID_HOST_TIME",
                f"host_perf_counter_ns 必须是非负整数或 None，实际 {host!r}",
            )
        host_interval = (
            None
            if host is None or self._prev_host_ns is None
            else int(host) - self._prev_host_ns
        )
        exposure = layout.exposure_time_actual_s
        nominal = layout.nominal_period_s

        if mode is SyncMode.LEGACY:
            timing = FrameTiming(
                frame_index=int(frame_index),
                segment=segment,
                mode=mode,
                camera_timestamp_ticks=None,
                camera_timestamp_frequency=layout.clock_hz,
                camera_timestamp_s=None,
                frame_interval_ticks=None,
                frame_interval_s=None,
                host_perf_counter_ns=host,
                host_interval_ns=host_interval,
                exposure_time_actual_s=exposure,
                nominal_period_s=nominal,
                timestamp_valid=False,
                frame_valid=True,
                dropped_frame_flag=False,
                duplicate_flag=False,
                clock_regressed_flag=False,
                interval_short_flag=False,
                clock_frequency_flag=False,
                flags=(FLAG_LEGACY,),
            )
            self._prev_tick = None
            self._prev_clock_hz = None
            self._prev_host_ns = host
            return timing

        frequency = layout.clock_hz
        if frequency is None:
            raise ConfigurationError(
                "CLOCK_FREQUENCY_MISSING",
                "时间戳模式必须有回读的 TimestampClockFrequency",
            )
        _require_int(
            frequency, "clock_hz", "INVALID_CLOCK_FREQUENCY", minimum=1
        )
        tick = parsed.timestamp_ticks
        if tick is not None:
            _validate_uint64(tick, "camera_timestamp_ticks", code="INVALID_TIMESTAMP_TICKS")

        flags: list[str] = []
        clock_mismatch = (
            self._expected_clock_hz is not None
            and frequency != self._expected_clock_hz
        )
        clock_changed = (
            self._prev_clock_hz is not None
            and frequency != self._prev_clock_hz
        )
        clock_flag = bool(clock_mismatch or clock_changed)
        if clock_mismatch:
            flags.append(FLAG_CLOCK_FREQUENCY_MISMATCH)
        if clock_changed:
            flags.append(FLAG_CLOCK_FREQUENCY_CHANGED)
        if nominal is None:
            flags.append(FLAG_NOMINAL_MISSING)

        duplicate = False
        regressed = False
        dropped = False
        short = False
        interval_ticks: int | None = None
        interval_s: float | None = None
        timestamp_valid = False
        frame_valid = False
        timestamp_s = (
            None if tick is None else tick / frequency
        )

        if tick is None:
            flags.append(FLAG_MISSING_TIMESTAMP)
        elif clock_flag:
            # 频率与期望不符或段内变化时，间隔换算不可信；保留原始 tick 与
            # 绝对秒，但标记时间字段无效，不计算帧间隔。
            timestamp_valid = False
            frame_valid = False
        elif self._prev_tick is None:
            timestamp_valid = True
            frame_valid = True
        else:
            delta = int(tick) - int(self._prev_tick)
            interval_ticks = delta
            interval_s = delta / frequency
            duplicate = delta == 0
            regressed = delta < 0
            if duplicate:
                flags.append(FLAG_DUPLICATE)
            if regressed:
                flags.append(FLAG_REGRESSED)
            nominal_ticks = (
                None if nominal is None else float(nominal) * frequency
            )
            if duplicate or regressed:
                # 与 R2 数据字典一致：非递增也计入 dropped_frame_flag。
                dropped = True
            elif (
                nominal_ticks is not None
                and delta > nominal_ticks * self._drop_factor
            ):
                dropped = True
            if dropped:
                flags.append(FLAG_DROPPED)
            if (
                not duplicate
                and not regressed
                and nominal_ticks is not None
                and 0 < delta < nominal_ticks * self._short_factor
            ):
                short = True
                flags.append(FLAG_SHORT)
            timestamp_valid = not (duplicate or regressed)
            frame_valid = timestamp_valid

        self._prev_tick = None if tick is None else int(tick)
        self._prev_clock_hz = int(frequency)
        self._prev_host_ns = host
        return FrameTiming(
            frame_index=int(frame_index),
            segment=segment,
            mode=mode,
            camera_timestamp_ticks=None if tick is None else int(tick),
            camera_timestamp_frequency=int(frequency),
            camera_timestamp_s=timestamp_s,
            frame_interval_ticks=interval_ticks,
            frame_interval_s=interval_s,
            host_perf_counter_ns=host,
            host_interval_ns=host_interval,
            exposure_time_actual_s=exposure,
            nominal_period_s=nominal,
            timestamp_valid=timestamp_valid,
            frame_valid=frame_valid,
            dropped_frame_flag=dropped,
            duplicate_flag=duplicate,
            clock_regressed_flag=regressed,
            interval_short_flag=short,
            clock_frequency_flag=clock_flag,
            flags=tuple(flags),
        )


# ---------------------------------------------------------------------------
# 可注入相机接口、Reader 与 Mock
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawFrame:
    """从相机源取得的单帧原始字节 + 成功返回后立即记录的主机诊断时间。

    ``release`` 是可选的一次性归还/清理回调（例如把 SDK 缓冲区
    ``AT_QueueBuffer`` 重新入队）。Reader 保证在解析并复制图像完成后才调用它；
    解析失败时也会在 finally 中调用。帧源可零拷贝返回 SDK 缓冲视图并在此回调
    归还缓冲，但此时 Reader 必须保持 ``copy_image=True``（默认）。
    """

    buffer: Any
    host_perf_counter_ns: int | None = None
    release: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        _optional_nonneg_int(
            self.host_perf_counter_ns,
            "host_perf_counter_ns",
            "INVALID_HOST_TIME",
        )
        if self.release is not None and not callable(self.release):
            raise ConfigurationError(
                "INVALID_RELEASE_CALLBACK", "release 必须可调用或为 None"
            )


@runtime_checkable
class CameraFrameSource(Protocol):
    """相机帧源协议：真实 SDK 包装器或 Mock 都实现这一个方法。

    返回的 ``RawFrame.buffer`` 必须在 Reader 调用 ``RawFrame.release`` 前保持
    有效；若帧源在返回前就归还 SDK 缓冲区，则必须返回独立副本。
    """

    def read_raw_frame(self) -> RawFrame:
        ...


@dataclass(frozen=True)
class TimedFrame:
    """Reader 输出：安全持有的图像、时序记录与可选元数据解析结果。"""

    image: bytes | memoryview
    timing: FrameTiming
    metadata: ParsedMetadata | None = None

    @property
    def frame_index(self) -> int:
        return self.timing.frame_index

    @property
    def camera_timestamp_ticks(self) -> int | None:
        return self.timing.camera_timestamp_ticks

    @property
    def mode(self) -> SyncMode:
        return self.timing.mode

    @property
    def image_nbytes(self) -> int:
        return len(self.image)


class CameraTimestampReader:
    """把可注入帧源、单帧解析和时序检查串起来的单读者 API。

    参数均为每段起采前已确认的配置（不读取 SDK）：
    ``layout``、``mode``、``expected_clock_hz``。时间戳模式在构造和
    ``begin_segment`` 时会显式拒绝缺失时钟频率、缺失名义周期、缺失元数据或
    频率与期望不符的配置，而不是静默降级。

    ``read_frame()`` 每次从源取一帧；解析失败会抛出带 ``frame_index`` 的
    :class:`CameraTimestampError`，且该接收序号已消耗（下一帧序号递增，
    保留缺口证据）。源耗尽时抛 ``EOFError``，不消耗序号。解析成功但时间戳
    重复/倒退/丢帧/频率异常时不会抛异常，而是在返回的 ``timing`` 中显式标记。
    """

    def __init__(
        self,
        source: CameraFrameSource,
        layout: CameraFrameLayout,
        *,
        mode: SyncMode | str = SyncMode.LEGACY,
        expected_clock_hz: int | None = None,
        drop_factor: float = DEFAULT_DROP_FACTOR,
        short_factor: float = DEFAULT_SHORT_FACTOR,
        copy_image: bool = True,
        require_image_chunk: bool = True,
        segment: int = 0,
    ) -> None:
        if not callable(getattr(source, "read_raw_frame", None)):
            raise ConfigurationError(
                "INVALID_CAMERA_SOURCE",
                "source 必须实现 read_raw_frame() -> RawFrame",
            )
        if not isinstance(copy_image, bool) or not isinstance(
            require_image_chunk, bool
        ):
            raise ConfigurationError(
                "INVALID_ARGUMENT",
                "copy_image / require_image_chunk 必须是 bool",
            )
        mode_value = SyncMode.coerce(mode)
        if expected_clock_hz is not None:
            _require_int(
                expected_clock_hz,
                "expected_clock_hz",
                "INVALID_CLOCK_FREQUENCY",
                minimum=1,
            )
        if not isinstance(layout, CameraFrameLayout):
            raise ConfigurationError(
                "INVALID_LAYOUT", "layout 必须是 CameraFrameLayout"
            )
        if mode_value is SyncMode.TIMESTAMP and layout.nominal_period_s is None:
            raise ConfigurationError(
                "FRAME_PERIOD_MISSING",
                "时间戳模式必须提供回读 FrameRate 对应的 nominal_period_s",
            )
        _check_layout_for_mode(layout, mode_value, expected_clock_hz)
        self._source = source
        self._layout = layout
        self._mode = mode_value
        self._expected_clock_hz = expected_clock_hz
        self._copy_image = copy_image
        self._require_image_chunk = require_image_chunk
        self._monitor = FrameTimingMonitor(
            expected_clock_hz=expected_clock_hz,
            drop_factor=drop_factor,
            short_factor=short_factor,
            segment=segment,
        )
        self._receive_index = 0

    @property
    def receive_index(self) -> int:
        """下一帧将使用的接收序号（0 起，已包含解析失败帧）。"""
        return self._receive_index

    @property
    def mode(self) -> SyncMode:
        return self._mode

    @property
    def layout(self) -> CameraFrameLayout:
        return self._layout

    @property
    def segment(self) -> int:
        return self._monitor.segment

    @property
    def monitor(self) -> FrameTimingMonitor:
        return self._monitor

    def begin_segment(
        self,
        *,
        layout: CameraFrameLayout | None = None,
        mode: SyncMode | str | None = None,
        segment: int | None = None,
    ) -> int:
        """切换到新采集段：校验新配置、清空间隔锚点，接收序号继续累加。"""
        new_layout = self._layout if layout is None else layout
        new_mode = self._mode if mode is None else SyncMode.coerce(mode)
        if not isinstance(new_layout, CameraFrameLayout):
            raise ConfigurationError(
                "INVALID_LAYOUT", "layout 必须是 CameraFrameLayout"
            )
        if (
            new_mode is SyncMode.TIMESTAMP
            and new_layout.nominal_period_s is None
        ):
            raise ConfigurationError(
                "FRAME_PERIOD_MISSING",
                "时间戳模式必须提供回读 FrameRate 对应的 nominal_period_s",
            )
        _check_layout_for_mode(
            new_layout, new_mode, self._expected_clock_hz
        )
        self._layout = new_layout
        self._mode = new_mode
        return self._monitor.begin_segment(segment)

    def read_frame(self) -> TimedFrame:
        receive_index = self._receive_index
        raw = self._source.read_raw_frame()
        if not isinstance(raw, RawFrame):
            raise ConfigurationError(
                "INVALID_RAW_FRAME",
                "相机源 read_raw_frame() 必须返回 RawFrame",
            )
        self._receive_index = receive_index + 1
        if raw.release is not None and not self._copy_image:
            try:
                raw.release()
            finally:
                raise ConfigurationError(
                    "RELEASE_REQUIRES_COPY",
                    "带 release 回调的 RawFrame 必须使用 copy_image=True，"
                    "否则归还缓冲区后 image 视图失效",
                )
        try:
            try:
                parsed = parse_frame(
                    raw.buffer,
                    self._layout,
                    mode=self._mode,
                    frame_index=receive_index,
                    host_perf_counter_ns=raw.host_perf_counter_ns,
                    segment=self._monitor.segment,
                    copy_image=self._copy_image,
                    require_image_chunk=self._require_image_chunk,
                )
            finally:
                # 先完成解析与（默认的）图像复制，再归还 SDK 缓冲区。
                if raw.release is not None:
                    raw.release()
            timing = self._monitor.observe(parsed)
        except CameraTimestampError as exc:
            if exc.frame_index is None:
                exc.frame_index = receive_index
            raise
        return TimedFrame(
            image=parsed.image,
            timing=timing,
            metadata=parsed.metadata,
        )


def build_sdk3_frame(
    image_payload: Any,
    *,
    timestamp_ticks: int | None = None,
    extra_chunks: Sequence[tuple[int, Any]] = (),
    frame_info: bytes | bytearray | memoryview | None = DEFAULT_FRAME_INFO,
) -> bytes:
    """构造与 SDK3 实测尾部布局一致的帧字节串（用于离线测试/Mock）。

    顺序为：图像载荷 + CID 0 块头，CID 1（可选），``extra_chunks``，
    CID 7（``frame_info`` 非 None 时）。每个块均为
    ``payload + CID(uint32 LE) + n(uint32 LE)``，``n = len(payload) + 4``。
    ``extra_chunks`` 可用任意长度 payload 构造未知 CID 变长块；保留 CID
    （0/1/7）不允许通过该参数注入。
    """
    image = _as_byte_view(image_payload).tobytes()
    if len(image) == 0:
        raise ConfigurationError(
            "INVALID_IMAGE_SIZE", "image_payload 不能为空"
        )
    parts: list[bytes] = [
        image,
        CID_IMAGE.to_bytes(4, "little")
        + (len(image) + 4).to_bytes(4, "little"),
    ]
    if timestamp_ticks is not None:
        tick = _validate_uint64(
            timestamp_ticks,
            "timestamp_ticks",
            code="INVALID_TIMESTAMP_TICKS",
        )
        parts.append(tick.to_bytes(8, "little"))
        parts.append(
            CID_TIMESTAMP.to_bytes(4, "little")
            + TIMESTAMP_FIELD_VALUE.to_bytes(4, "little")
        )
    for item in extra_chunks:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ConfigurationError(
                "INVALID_EXTRA_CHUNK",
                f"extra_chunks 元素必须是 (cid, payload)，实际 {item!r}",
            )
        cid, payload = item
        if not _is_int(cid) or cid < 0 or cid > 0xFFFFFFFF:
            raise ConfigurationError(
                "INVALID_EXTRA_CHUNK", f"CID 必须是 uint32，实际 {cid!r}"
            )
        if cid in (CID_IMAGE, CID_TIMESTAMP, CID_FRAME_INFO):
            raise ConfigurationError(
                "INVALID_EXTRA_CHUNK",
                f"extra_chunks 不得注入保留 CID {cid}",
            )
        payload_bytes = _as_byte_view(payload).tobytes()
        parts.append(payload_bytes)
        parts.append(
            int(cid).to_bytes(4, "little")
            + (len(payload_bytes) + 4).to_bytes(4, "little")
        )
    if frame_info is not None:
        info = _as_byte_view(frame_info).tobytes()
        parts.append(info)
        parts.append(
            CID_FRAME_INFO.to_bytes(4, "little")
            + (len(info) + 4).to_bytes(4, "little")
        )
    return b"".join(parts)


class MockCamera:
    """不访问 SDK 的确定性帧源，用于离线测试与回放注入。

    * 时间戳模式：``ticks`` 必须给出每帧 uint64 tick；默认生成全零图像，
      可用 ``image_factory(index) -> bytes`` 生成可辨识像素载荷。
    * 旧模式：不能给 ``ticks``；帧为纯图像载荷（无元数据尾部）。
    * ``host_perf_counter_ns`` 可逐帧显式给出（允许 ``None`` 表示主机时间缺失），
      也可由 ``host_start_ns + i × host_step_ns`` 生成；主机时间与 tick 独立。
    * ``extra_chunks`` 会加入每个时间戳帧，用于覆盖变长未知 CID。
    """

    def __init__(
        self,
        layout: CameraFrameLayout,
        *,
        mode: SyncMode | str = SyncMode.LEGACY,
        ticks: Sequence[int] | None = None,
        host_perf_counter_ns: Sequence[int | None] | None = None,
        frame_count: int | None = None,
        host_start_ns: int = 0,
        host_step_ns: int = 16_000_000,
        image_factory: Callable[[int], Any] | None = None,
        extra_chunks: Sequence[tuple[int, Any]] = (),
        frame_info: bytes | bytearray | memoryview | None = DEFAULT_FRAME_INFO,
    ) -> None:
        if not isinstance(layout, CameraFrameLayout):
            raise ConfigurationError(
                "INVALID_LAYOUT", "layout 必须是 CameraFrameLayout"
            )
        mode_value = SyncMode.coerce(mode)
        if image_factory is not None and not callable(image_factory):
            raise ConfigurationError(
                "INVALID_ARGUMENT", "image_factory 必须可调用或为 None"
            )
        _require_int(host_start_ns, "host_start_ns", "INVALID_HOST_TIME")
        _require_int(host_step_ns, "host_step_ns", "INVALID_HOST_TIME")
        if frame_count is not None:
            frame_count = _require_int(
                frame_count, "frame_count", "INVALID_FRAME_COUNT"
            )

        if mode_value is SyncMode.TIMESTAMP:
            if ticks is None:
                raise ConfigurationError(
                    "MOCK_TICKS_REQUIRED", "时间戳模式 MockCamera 必须提供 ticks"
                )
            tick_list = [
                _validate_uint64(
                    tick,
                    "ticks",
                    code="INVALID_TIMESTAMP_TICKS",
                )
                for tick in ticks
            ]
            n_frames = len(tick_list)
            if frame_count is not None and frame_count != n_frames:
                raise ConfigurationError(
                    "MOCK_FRAME_COUNT_MISMATCH",
                    f"frame_count={frame_count} 与 ticks 长度 {n_frames} 不一致",
                )
        else:
            if ticks is not None:
                raise ConfigurationError(
                    "MOCK_TICKS_FORBIDDEN",
                    "legacy 模式 MockCamera 不得提供 ticks",
                )
            tick_list = None
            if host_perf_counter_ns is not None:
                n_frames = len(host_perf_counter_ns)
                if frame_count is not None and frame_count != n_frames:
                    raise ConfigurationError(
                        "MOCK_FRAME_COUNT_MISMATCH",
                        f"frame_count={frame_count} 与主机时间序列长度 "
                        f"{n_frames} 不一致",
                    )
            elif frame_count is not None:
                n_frames = frame_count
            else:
                raise ConfigurationError(
                    "MOCK_FRAME_COUNT_MISSING",
                    "legacy 模式 MockCamera 需要 frame_count 或 "
                    "host_perf_counter_ns",
                )

        host_list: list[int | None] | None
        if host_perf_counter_ns is not None:
            host_list = [
                _optional_nonneg_int(
                    value, "host_perf_counter_ns", "INVALID_HOST_TIME"
                )
                for value in host_perf_counter_ns
            ]
            if len(host_list) != n_frames:
                raise ConfigurationError(
                    "MOCK_HOST_COUNT_MISMATCH",
                    f"主机时间序列长度 {len(host_list)} 与帧数 "
                    f"{n_frames} 不一致",
                )
        else:
            host_list = None

        normalized_extras: list[tuple[int, bytes]] = []
        for item in extra_chunks:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ConfigurationError(
                    "INVALID_EXTRA_CHUNK",
                    f"extra_chunks 元素必须是 (cid, payload)，实际 {item!r}",
                )
            cid, payload = item
            if (
                not _is_int(cid)
                or cid < 0
                or cid > 0xFFFFFFFF
                or cid in (CID_IMAGE, CID_TIMESTAMP, CID_FRAME_INFO)
            ):
                raise ConfigurationError(
                    "INVALID_EXTRA_CHUNK",
                    f"不支持的扩展 CID {cid!r}",
                )
            normalized_extras.append(
                (int(cid), _as_byte_view(payload).tobytes())
            )
        info = None if frame_info is None else _as_byte_view(frame_info).tobytes()

        self._layout = layout
        self._mode = mode_value
        self._ticks = tick_list
        self._hosts = host_list
        self._host_start_ns = int(host_start_ns)
        self._host_step_ns = int(host_step_ns)
        self._frame_count = n_frames
        self._image_factory = image_factory
        self._extra_chunks = tuple(normalized_extras)
        self._frame_info = info
        self._index = 0

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @property
    def index(self) -> int:
        return self._index

    @property
    def remaining(self) -> int:
        return self._frame_count - self._index

    def reset(self) -> None:
        self._index = 0

    def read_raw_frame(self) -> RawFrame:
        if self._index >= self._frame_count:
            raise EOFError(
                f"MockCamera 帧已耗尽（共 {self._frame_count} 帧）"
            )
        i = self._index
        if self._image_factory is None:
            image = bytes(self._layout.pixel_payload_bytes)
        else:
            image = _as_byte_view(self._image_factory(i)).tobytes()
            if len(image) != self._layout.pixel_payload_bytes:
                raise ConfigurationError(
                    "MOCK_IMAGE_SIZE_MISMATCH",
                    f"image_factory 返回 {len(image)} 字节，应为 "
                    f"{self._layout.pixel_payload_bytes} 字节",
                )
        if self._hosts is not None:
            host = self._hosts[i]
        else:
            host = self._host_start_ns + i * self._host_step_ns
        if self._mode is SyncMode.TIMESTAMP:
            assert self._ticks is not None
            frame = build_sdk3_frame(
                image,
                timestamp_ticks=self._ticks[i],
                extra_chunks=self._extra_chunks,
                frame_info=self._frame_info,
            )
        else:
            frame = image
        self._index = i + 1
        return RawFrame(buffer=frame, host_perf_counter_ns=host)
