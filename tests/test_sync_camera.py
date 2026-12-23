"""离线测试：app/sync/camera_timestamp.py（不访问相机 SDK / 硬件）。

在 acquisition_app 目录运行：

    python -m unittest tests.test_sync_camera -v
    python -m unittest discover -s tests -p "test_sync_camera.py" -v

测试包含从 R2 交付包 ``05_timestamp_stability/.../compatibility/sdk_check.json``
摘录的真实 40 字节元数据尾部（CID 0 / 1 / 7）与真实 tick，以及合成损坏样例。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

# 直接按文件加载本子模块，避免离线测试被同包其他并行模块（XPS 锁存适配层）
# 尚未完备时的 __init__.py 导入阻塞；生产路径仍为 import sync.camera_timestamp。
_MODULE_PATH = APP_DIR / "sync" / "camera_timestamp.py"
_spec = importlib.util.spec_from_file_location("sync_camera_timestamp", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
ct = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ct
_spec.loader.exec_module(ct)


# ---- R2 真实证据（sdk_check.json examples[0]） ------------------------------
REAL_IMAGE_BYTES = 2_097_152
REAL_FRAME_BYTES = 2_097_192
REAL_TICK = 109221586978
REAL_HZ = 40_000_000
REAL_PERIOD_S = 0.011724845
REAL_EXPOSURE_S = 0.0003972957746478873
REAL_TAIL_HEX = (
    "0000000004002000"  # CID 0 + n=2097156 (图像块尾头)
    "22281d6e19000000"  # uint64 tick = 109221586978
    "010000000c000000"  # CID 1 + n=12
    "0008000004000407"  # CID 7 的 8 字节不透明载荷
    "070000000c000000"  # CID 7 + n=12
)
assert int.from_bytes(bytes.fromhex(REAL_TAIL_HEX)[8:16], "little") == REAL_TICK

SMALL_PIXEL_BYTES = 64  # 8×4, stride 16, Mono16
SMALL_STRIDE = 16
SMALL_WIDTH = 8
SMALL_HEIGHT = 4


def real_layout(**overrides):
    values = dict(
        width=1024,
        height=1024,
        stride_bytes=2048,
        image_size_bytes=REAL_FRAME_BYTES,
        clock_hz=REAL_HZ,
        nominal_period_s=REAL_PERIOD_S,
        exposure_time_actual_s=REAL_EXPOSURE_S,
    )
    values.update(overrides)
    return ct.CameraFrameLayout(**values)


def small_layout(*, image_size_bytes=88, clock_hz=40_000_000, nominal_period_s=0.001, **kw):
    return ct.CameraFrameLayout(
        width=SMALL_WIDTH,
        height=SMALL_HEIGHT,
        stride_bytes=SMALL_STRIDE,
        image_size_bytes=image_size_bytes,
        clock_hz=clock_hz,
        nominal_period_s=nominal_period_s,
        exposure_time_actual_s=0.0004,
        **kw,
    )


def block(cid: int, payload: bytes) -> bytes:
    """按实测块格式编码：[payload][CID u32][n u32]，n=payload+4。"""
    return (
        payload
        + cid.to_bytes(4, "little")
        + (len(payload) + 4).to_bytes(4, "little")
    )


def sdk_frame(image: bytes, chunks, *, include_image_chunk=True) -> bytes:
    parts = [image]
    if include_image_chunk:
        parts.append(
            (0).to_bytes(4, "little")
            + (len(image) + 4).to_bytes(4, "little")
        )
    for cid, payload in chunks:
        parts.append(block(cid, payload))
    return b"".join(parts)


def small_timestamp_frame(tick: int, *, extras=(), frame_info=None) -> bytes:
    return ct.build_sdk3_frame(
        bytes(SMALL_PIXEL_BYTES),
        timestamp_ticks=tick,
        extra_chunks=extras,
        frame_info=frame_info,
    )


def parse_small_tick(tick: int, *, frame_index=None, host=None, segment=None, layout=None):
    frame = small_timestamp_frame(tick)
    if layout is None:
        layout = small_layout()
    return ct.parse_frame(
        frame,
        layout,
        mode="camera_timestamp",
        frame_index=frame_index,
        host_perf_counter_ns=host,
        segment=segment,
    )


class TestRealEvidenceAndLayout(unittest.TestCase):
    def test_real_r2_tail_parses_to_known_tick(self):
        raw = bytes(REAL_IMAGE_BYTES) + bytes.fromhex(REAL_TAIL_HEX)
        self.assertEqual(len(raw), REAL_FRAME_BYTES)
        parsed = ct.parse_frame(
            raw,
            real_layout(),
            mode="camera_timestamp",
            frame_index=7,
            host_perf_counter_ns=141_659_979_100,
            segment=2,
        )
        self.assertEqual(parsed.timestamp_ticks, REAL_TICK)
        self.assertEqual(parsed.camera_timestamp_ticks_decimal, "109221586978")
        self.assertEqual(parsed.image_nbytes, REAL_IMAGE_BYTES)
        self.assertEqual(parsed.image, bytes(REAL_IMAGE_BYTES))
        self.assertIs(parsed.mode, ct.SyncMode.TIMESTAMP)
        self.assertEqual(parsed.frame_index, 7)
        self.assertEqual(parsed.host_perf_counter_ns, 141_659_979_100)
        self.assertEqual(parsed.segment, 2)
        self.assertTrue(parsed.image_is_copied)
        metadata = parsed.metadata
        self.assertIsNotNone(metadata)
        self.assertEqual(metadata.metadata_bytes, 40)
        self.assertEqual([c.cid for c in metadata.chunks], [0, 1, 7])
        self.assertEqual(
            [c.length_field for c in metadata.chunks], [2097156, 12, 12]
        )
        self.assertEqual(
            [c.payload_length for c in metadata.chunks], [2097152, 8, 8]
        )
        self.assertEqual(
            [c.offset for c in metadata.chunks],
            [0, REAL_IMAGE_BYTES + 8, REAL_IMAGE_BYTES + 24],
        )
        self.assertEqual(
            [c.total_bytes for c in metadata.chunks], [2097160, 16, 16]
        )
        self.assertEqual(metadata.metadata_tail, bytes.fromhex(REAL_TAIL_HEX))
        ts_chunk = metadata.timestamp_chunk
        self.assertIsNotNone(ts_chunk)
        self.assertEqual(
            metadata.payload_of(ts_chunk), REAL_TICK.to_bytes(8, "little")
        )
        info_chunk = metadata.chunks_for(7)[0]
        self.assertEqual(
            metadata.payload_of(info_chunk), bytes.fromhex("0008000004000407")
        )

    def test_builder_reproduces_real_40_byte_tail_and_tick(self):
        built = ct.build_sdk3_frame(
            bytes(REAL_IMAGE_BYTES), timestamp_ticks=REAL_TICK
        )
        self.assertEqual(len(built), REAL_FRAME_BYTES)
        self.assertEqual(built[REAL_IMAGE_BYTES:], bytes.fromhex(REAL_TAIL_HEX))

    def test_legacy_mode_structure_and_monitor(self):
        layout = real_layout(image_size_bytes=REAL_IMAGE_BYTES)
        raw = bytes([0xAA, 0xBB]) * (REAL_IMAGE_BYTES // 2)
        parsed = ct.parse_frame(raw, layout, mode="legacy")
        self.assertIs(parsed.mode, ct.SyncMode.LEGACY)
        self.assertIsNone(parsed.timestamp_ticks)
        self.assertIsNone(parsed.metadata)
        self.assertEqual(parsed.image, raw)
        timing = ct.FrameTimingMonitor().observe(parsed)
        self.assertFalse(timing.timestamp_valid)
        self.assertTrue(timing.frame_valid)
        self.assertIsNone(timing.camera_timestamp_ticks)
        self.assertIsNone(timing.frame_interval_s)
        self.assertEqual(timing.flags, (ct.FLAG_LEGACY,))
        self.assertFalse(timing.dropped_frame_flag)
        # 旧模式 + 时间戳模式都用同一套布局校验，但旧模式 layout 不得含元数据字节
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.parse_frame(raw, real_layout(), mode="legacy")
        self.assertEqual(cm.exception.code, "LAYOUT_MODE_MISMATCH")

    def test_other_encoding_layout_is_accepted_for_legacy(self):
        layout = ct.CameraFrameLayout(
            width=2560,
            height=2160,
            stride_bytes=3840,
            image_size_bytes=8_294_400,
            pixel_encoding="Mono12Packed",
        )
        self.assertEqual(layout.pixel_payload_bytes, 8_294_400)
        self.assertEqual(layout.metadata_bytes, 0)
        parsed = ct.parse_frame(bytes(8_294_400), layout, mode="legacy")
        self.assertEqual(parsed.image_nbytes, 8_294_400)

    def test_layout_validation(self):
        cases = [
            (dict(width=0), "LAYOUT_INVALID_DIMENSION"),
            (dict(width=True), "LAYOUT_INVALID_DIMENSION"),
            (dict(stride_bytes=15), "LAYOUT_INVALID_STRIDE"),
            (dict(image_size_bytes=63), "LAYOUT_IMAGE_TOO_SMALL"),
            (dict(clock_hz=0), "LAYOUT_INVALID_CLOCK"),
            (dict(nominal_period_s=float("nan")), "LAYOUT_INVALID_PERIOD"),
            (dict(exposure_time_actual_s=-1), "LAYOUT_INVALID_EXPOSURE"),
        ]
        base = dict(
            width=8,
            height=4,
            stride_bytes=16,
            image_size_bytes=64,
            clock_hz=40_000_000,
            nominal_period_s=0.001,
            exposure_time_actual_s=0.0004,
        )
        for overrides, code in cases:
            values = dict(base)
            values.update(overrides)
            with self.subTest(code=code, overrides=overrides):
                with self.assertRaises(ct.CameraTimestampError) as cm:
                    ct.CameraFrameLayout(**values)
                self.assertEqual(cm.exception.code, code)


class TestMetadataParser(unittest.TestCase):
    def test_variable_length_unknown_chunks_preserved(self):
        image = bytes(range(SMALL_PIXEL_BYTES))
        tick = 1234567890123456789
        extras = [
            (99, b""),  # n=4，零长度 payload 块
            (42, b"\x01\x02\x03"),
            (300, bytes(range(17))),
            (4000, b"x" * 64),
        ]
        frame = ct.build_sdk3_frame(
            image, timestamp_ticks=tick, extra_chunks=extras, frame_info=b"abc"
        )
        metadata = ct.parse_metadata(frame, image_bytes=len(image))
        self.assertEqual(
            [c.cid for c in metadata.chunks], [0, 1, 99, 42, 300, 4000, 7]
        )
        self.assertEqual(
            [c.payload_length for c in metadata.chunks],
            [64, 8, 0, 3, 17, 64, 3],
        )
        self.assertEqual(
            [c.length_field for c in metadata.chunks][1:],
            [12, 4, 7, 21, 68, 7],
        )
        self.assertEqual(metadata.timestamp_ticks, tick)
        self.assertEqual(metadata.payload_of(metadata.chunks[2]), b"")
        self.assertEqual(metadata.payload_of(metadata.chunks[3]), b"\x01\x02\x03")
        self.assertEqual(metadata.payload_of(metadata.chunks[4]), bytes(range(17)))
        self.assertEqual(metadata.payload_of(metadata.chunks[5]), b"x" * 64)
        self.assertEqual(metadata.payload_of(metadata.chunks[6]), b"abc")
        self.assertEqual(
            metadata.payload_of(metadata.chunks[0], image=image), image
        )
        # 同一缓冲区也能走 parse_frame 并保留未知块
        layout = ct.CameraFrameLayout(
            8, 4, 16, len(frame), 40_000_000, 0.001, 0.0004
        )
        parsed = ct.parse_frame(frame, layout, mode="camera_timestamp")
        self.assertEqual(parsed.timestamp_ticks, tick)
        self.assertEqual(
            [c.cid for c in parsed.metadata.chunks],
            [0, 1, 99, 42, 300, 4000, 7],
        )

    def test_uint64_max_tick_and_zero_tick(self):
        for tick in (0, (1 << 64) - 1, (1 << 63) + 12345):
            with self.subTest(tick=tick):
                frame = ct.build_sdk3_frame(
                    bytes(SMALL_PIXEL_BYTES),
                    timestamp_ticks=tick,
                    frame_info=None,
                )
                metadata = ct.parse_metadata(
                    frame, image_bytes=SMALL_PIXEL_BYTES
                )
                self.assertEqual(metadata.timestamp_ticks, tick)
                self.assertIsNotNone(metadata.timestamp_ticks)
                layout = ct.CameraFrameLayout(
                    8, 4, 16, len(frame), 40_000_000, 0.001
                )
                parsed = ct.parse_frame(frame, layout, mode="camera_timestamp")
                self.assertEqual(parsed.camera_timestamp_ticks, tick)
                self.assertEqual(
                    parsed.camera_timestamp_ticks_decimal, str(tick)
                )
                if tick == (1 << 64) - 1:
                    self.assertEqual(
                        parsed.camera_timestamp_ticks_decimal,
                        "18446744073709551615",
                    )

    def test_builder_rejects_invalid_tick_and_reserved_extra_cid(self):
        with self.assertRaises(ct.CameraTimestampError) as cm:
            ct.build_sdk3_frame(bytes(8), timestamp_ticks=1 << 64)
        self.assertEqual(cm.exception.code, "INVALID_TIMESTAMP_TICKS")
        with self.assertRaises(ct.CameraTimestampError) as cm:
            ct.build_sdk3_frame(
                bytes(8), timestamp_ticks=1, extra_chunks=[(1, b"abc")]
            )
        self.assertEqual(cm.exception.code, "INVALID_EXTRA_CHUNK")
        with self.assertRaises(ct.CameraTimestampError) as cm:
            ct.build_sdk3_frame(bytes(8), timestamp_ticks=-1)
        self.assertEqual(cm.exception.code, "INVALID_TIMESTAMP_TICKS")

    def test_corrupt_metadata_boundaries_raise_specific_codes(self):
        image = bytes(range(SMALL_PIXEL_BYTES))
        tick_payload = REAL_TICK.to_bytes(8, "little")

        def expect(code, frame, **kwargs):
            with self.assertRaises(ct.MetadataFormatError) as cm:
                ct.parse_metadata(frame, image_bytes=SMALL_PIXEL_BYTES, **kwargs)
            self.assertEqual(cm.exception.code, code)

        expect("BUFFER_TOO_SMALL", image[:-1])
        # 空元数据区：require_image_chunk / require_timestamp 的显式失败
        expect("MISSING_IMAGE_CHUNK", image)
        expect(
            "MISSING_TIMESTAMP",
            image,
            require_image_chunk=False,
        )
        # 只剩 4 字节，块头不足 8 字节
        expect("TRUNCATED_CHUNK_HEADER", image + b"\x00" * 4)
        expect("TRUNCATED_CHUNK_HEADER", image + b"\x00" * 3)
        # n < 4
        expect(
            "CHUNK_LENGTH_TOO_SMALL",
            image + (7).to_bytes(4, "little") + (3).to_bytes(4, "little"),
        )
        # n 巨大导致块越出缓冲区
        expect(
            "CHUNK_OUT_OF_BOUNDS",
            image + (7).to_bytes(4, "little") + (0xFFFFFFFF).to_bytes(4, "little"),
        )
        # CID 1 的 payload 侵入图像区
        expect(
            "TIMESTAMP_OVERLAPS_IMAGE",
            image + (1).to_bytes(4, "little") + (12).to_bytes(4, "little"),
        )
        # 没有 CID 0 图像块，但其他块恰好填满到图像边界
        expect(
            "MISSING_IMAGE_CHUNK",
            image + block(1, tick_payload) + block(7, b"12345678"),
        )
        # CID 0 块长不足/不是从偏移 0 覆盖整幅图像
        expect("BAD_IMAGE_CHUNK", image + block(0, image))
        # CID 1 的 n 不等于 12
        expect(
            "BAD_TIMESTAMP_LENGTH",
            sdk_frame(image, [(1, b"\x00" * 12), (7, b"12345678")]),
        )
        # 重复 CID 1
        expect(
            "DUPLICATE_TIMESTAMP",
            sdk_frame(image, [(1, tick_payload), (1, tick_payload)]),
        )
        # 缺失 CID 1
        expect(
            "MISSING_TIMESTAMP",
            sdk_frame(image, [(7, b"12345678")]),
        )
        # 块数量上限
        frame = ct.build_sdk3_frame(
            image,
            timestamp_ticks=5,
            frame_info=None,
            extra_chunks=((99, b"ab"),),
        )
        with self.assertRaises(ct.MetadataFormatError) as cm:
            ct.parse_metadata(frame, image_bytes=len(image), max_chunks=2)
        self.assertEqual(cm.exception.code, "TOO_MANY_CHUNKS")
        # 尾部夹带不对齐的杂散字节
        good = ct.build_sdk3_frame(
            image, timestamp_ticks=5, frame_info=None
        )
        with self.assertRaises(ct.MetadataFormatError):
            ct.parse_metadata(good + b"\x00\x01\x02", image_bytes=len(image))

        # 合法最小帧的 CID 1 长度正常（对照）
        ok = ct.parse_metadata(
            sdk_frame(image, [(1, tick_payload), (7, b"12345678")]),
            image_bytes=len(image),
        )
        self.assertEqual(ok.timestamp_ticks, REAL_TICK)

    def test_parse_frame_size_and_mode_errors(self):
        image = bytes(SMALL_PIXEL_BYTES)
        good = ct.build_sdk3_frame(image, timestamp_ticks=5, frame_info=None)
        self.assertEqual(len(good), 88)
        layout = small_layout()
        with self.assertRaises(ct.MetadataFormatError) as cm:
            ct.parse_frame(good[:-1], layout, mode="camera_timestamp")
        self.assertEqual(cm.exception.code, "BUFFER_SIZE_MISMATCH")
        with self.assertRaises(ct.MetadataFormatError) as cm:
            ct.parse_frame(good + b"\x00", layout, mode="camera_timestamp")
        self.assertEqual(cm.exception.code, "BUFFER_SIZE_MISMATCH")

        # 时间戳模式但布局没有元数据字节
        no_meta_layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        with self.assertRaises(ct.MetadataFormatError) as cm:
            ct.parse_frame(image, no_meta_layout, mode="camera_timestamp")
        self.assertEqual(cm.exception.code, "METADATA_ABSENT")
        # 时间戳模式缺时钟
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.parse_frame(
                good,
                small_layout(clock_hz=None),
                mode="camera_timestamp",
            )
        self.assertEqual(cm.exception.code, "CLOCK_FREQUENCY_MISSING")
        # 未知模式
        with self.assertRaises(ct.UnsupportedModeError) as cm:
            ct.parse_frame(good, layout, mode="camera_timestamp_xps_latch")
        self.assertEqual(cm.exception.code, "UNSUPPORTED_MODE")

    def test_copy_image_is_independent_by_default(self):
        image = bytes(SMALL_PIXEL_BYTES)
        legacy_layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        buffer = bytearray(image)
        parsed = ct.parse_frame(buffer, legacy_layout, mode="legacy")
        buffer[0] = 0xFF
        self.assertEqual(parsed.image[0], 0)
        self.assertTrue(parsed.image_is_copied)
        # 显式关闭复制时会在同一缓冲区上产生视图
        buffer2 = bytearray(image)
        view_parsed = ct.parse_frame(
            buffer2, legacy_layout, mode="legacy", copy_image=False
        )
        buffer2[0] = 0xEE
        self.assertEqual(view_parsed.image[0], 0xEE)
        self.assertFalse(view_parsed.image_is_copied)

        # 时间戳帧默认复制，图像字节不受尾部影响
        frame = bytearray(small_timestamp_frame(5))
        parsed_ts = ct.parse_frame(frame, small_layout(), mode="camera_timestamp")
        frame[0] = 0x77
        self.assertEqual(parsed_ts.image[0], 0)
        self.assertEqual(parsed_ts.image_nbytes, SMALL_PIXEL_BYTES)


class TestFrameTimingMonitor(unittest.TestCase):
    def test_real_interval_sequence_has_no_flags(self):
        ticks = [109221586978, 109222055972, 109222524966, 109222993959]
        hosts = [21248312300, 21260086900, 21271788800, 21283490700]
        layout = small_layout(nominal_period_s=REAL_PERIOD_S)
        monitor = ct.FrameTimingMonitor(expected_clock_hz=REAL_HZ)
        timings = []
        for i, tick in enumerate(ticks):
            parsed = parse_small_tick(
                tick, frame_index=i, host=hosts[i], layout=layout
            )
            timings.append(monitor.observe(parsed))
        self.assertEqual(
            [t.frame_interval_ticks for t in timings],
            [None, 468994, 468994, 468993],
        )
        self.assertAlmostEqual(
            timings[1].frame_interval_s, 468994 / REAL_HZ, places=12
        )
        self.assertAlmostEqual(
            timings[3].frame_interval_s, 468993 / REAL_HZ, places=12
        )
        for t in timings:
            self.assertTrue(t.frame_valid)
            self.assertTrue(t.timestamp_valid)
            self.assertFalse(t.dropped_frame_flag)
            self.assertFalse(t.duplicate_flag)
            self.assertFalse(t.clock_regressed_flag)
            self.assertFalse(t.interval_short_flag)
            self.assertFalse(t.clock_frequency_flag)
            self.assertEqual(t.flags, ())
            self.assertEqual(t.camera_timestamp_frequency, REAL_HZ)
        self.assertIsNone(timings[0].frame_interval_s)
        self.assertEqual(
            timings[0].camera_timestamp_s, ticks[0] / REAL_HZ
        )
        self.assertEqual(
            [t.host_interval_ns for t in timings],
            [None, 11774600, 11701900, 11701900],
        )
        self.assertEqual(timings[0].host_perf_counter_ns, hosts[0])

    def test_duplicate_zero_and_regression_negative_preserved(self):
        layout = small_layout()  # 40 MHz, nominal 1 ms = 40000 ticks
        monitor = ct.FrameTimingMonitor()
        first = monitor.observe(parse_small_tick(1000, layout=layout, host=10))
        self.assertTrue(first.frame_valid)
        dup = monitor.observe(parse_small_tick(1000, layout=layout, host=20))
        self.assertTrue(dup.duplicate_flag)
        self.assertFalse(dup.clock_regressed_flag)
        self.assertTrue(dup.dropped_frame_flag)
        self.assertFalse(dup.timestamp_valid)
        self.assertFalse(dup.frame_valid)
        self.assertEqual(dup.frame_interval_ticks, 0)
        self.assertEqual(dup.frame_interval_s, 0.0)
        self.assertIn(ct.FLAG_DUPLICATE, dup.flags)
        self.assertIn(ct.FLAG_DROPPED, dup.flags)
        self.assertEqual(dup.host_interval_ns, 10)

        reg = monitor.observe(parse_small_tick(900, layout=layout, host=30))
        self.assertFalse(reg.duplicate_flag)
        self.assertTrue(reg.clock_regressed_flag)
        self.assertTrue(reg.dropped_frame_flag)
        self.assertFalse(reg.frame_valid)
        self.assertEqual(reg.frame_interval_ticks, -100)
        self.assertEqual(reg.frame_interval_s, -100 / 40_000_000)
        self.assertIn(ct.FLAG_REGRESSED, reg.flags)

    def test_dropped_gap_and_short_interval(self):
        layout = small_layout()
        monitor = ct.FrameTimingMonitor(drop_factor=1.5, short_factor=0.5)
        monitor.observe(parse_small_tick(1000, layout=layout))
        gap = monitor.observe(parse_small_tick(1000 + 60001, layout=layout))
        self.assertTrue(gap.dropped_frame_flag)
        self.assertFalse(gap.duplicate_flag)
        self.assertFalse(gap.clock_regressed_flag)
        self.assertFalse(gap.interval_short_flag)
        self.assertTrue(gap.timestamp_valid)
        self.assertTrue(gap.frame_valid)  # 缺口可疑，但时间字段本身有效
        self.assertEqual(gap.frame_interval_ticks, 60001)
        self.assertIn(ct.FLAG_DROPPED, gap.flags)

        monitor2 = ct.FrameTimingMonitor()
        monitor2.observe(parse_small_tick(1000, layout=layout))
        short = monitor2.observe(parse_small_tick(1000 + 10000, layout=layout))
        self.assertFalse(short.dropped_frame_flag)
        self.assertTrue(short.interval_short_flag)
        self.assertTrue(short.frame_valid)
        self.assertTrue(short.timestamp_valid)
        self.assertIn(ct.FLAG_SHORT, short.flags)

        # 恰好 1.5 倍名义周期不触发“超过 1.5 倍”
        monitor3 = ct.FrameTimingMonitor()
        monitor3.observe(parse_small_tick(1000, layout=layout))
        boundary = monitor3.observe(parse_small_tick(1000 + 60000, layout=layout))
        self.assertFalse(boundary.dropped_frame_flag)

    def test_first_frame_and_host_missing_are_not_fabricated(self):
        layout = small_layout()
        monitor = ct.FrameTimingMonitor()
        first = monitor.observe(parse_small_tick(1234, layout=layout, host=None))
        self.assertIsNone(first.frame_interval_ticks)
        self.assertIsNone(first.frame_interval_s)
        self.assertIsNone(first.host_perf_counter_ns)
        self.assertIsNone(first.host_interval_ns)
        self.assertEqual(first.camera_timestamp_ticks, 1234)
        self.assertEqual(first.camera_timestamp_s, 1234 / 40_000_000)
        self.assertTrue(first.frame_valid)
        second = monitor.observe(parse_small_tick(1234 + 40000, layout=layout, host=100))
        self.assertIsNone(second.host_interval_ns)
        self.assertEqual(second.host_perf_counter_ns, 100)
        third = monitor.observe(parse_small_tick(1234 + 80000, layout=layout, host=250))
        self.assertEqual(third.host_interval_ns, 150)

    def test_clock_frequency_mismatch_and_runtime_change(self):
        # 期望频率与实际回读不一致：显式标志，且不产生假间隔
        layout30 = small_layout(clock_hz=30_000_000)
        monitor = ct.FrameTimingMonitor(expected_clock_hz=40_000_000)
        mismatch = monitor.observe(parse_small_tick(1000, layout=layout30))
        self.assertTrue(mismatch.clock_frequency_flag)
        self.assertIn(ct.FLAG_CLOCK_FREQUENCY_MISMATCH, mismatch.flags)
        self.assertFalse(mismatch.timestamp_valid)
        self.assertFalse(mismatch.frame_valid)
        self.assertIsNone(mismatch.frame_interval_ticks)
        self.assertIsNone(mismatch.frame_interval_s)
        self.assertEqual(mismatch.camera_timestamp_s, 1000 / 30_000_000)

        # 同段内回读频率变化：该帧标记，下一帧起在新频率下重新起算
        layout_t = small_layout(clock_hz=40_000_000)
        layout_t2 = small_layout(clock_hz=20_000_000)
        mon = ct.FrameTimingMonitor()
        a = mon.observe(parse_small_tick(1000, layout=layout_t))
        self.assertEqual(a.flags, ())
        changed = mon.observe(parse_small_tick(1300, layout=layout_t2))
        self.assertTrue(changed.clock_frequency_flag)
        self.assertIn(ct.FLAG_CLOCK_FREQUENCY_CHANGED, changed.flags)
        self.assertFalse(changed.frame_valid)
        self.assertIsNone(changed.frame_interval_s)
        nxt = mon.observe(parse_small_tick(2000, layout=layout_t2))
        self.assertFalse(nxt.clock_frequency_flag)
        self.assertEqual(nxt.frame_interval_ticks, 700)
        self.assertEqual(nxt.frame_interval_s, 700 / 20_000_000)
        self.assertTrue(nxt.frame_valid)

    def test_nominal_period_missing_is_visible(self):
        layout = small_layout(nominal_period_s=None)
        monitor = ct.FrameTimingMonitor()
        first = monitor.observe(parse_small_tick(1000, layout=layout))
        self.assertIn(ct.FLAG_NOMINAL_MISSING, first.flags)
        second = monitor.observe(parse_small_tick(2000, layout=layout))
        self.assertIn(ct.FLAG_NOMINAL_MISSING, second.flags)
        self.assertFalse(second.dropped_frame_flag)
        self.assertFalse(second.interval_short_flag)
        self.assertEqual(second.frame_interval_ticks, 1000)

    def test_segment_reset_and_mode_switch_no_false_interval(self):
        ts_layout = small_layout()
        legacy_layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        monitor = ct.FrameTimingMonitor()
        mon_first = monitor.observe(
            parse_small_tick(1000, layout=ts_layout, segment=0)
        )
        self.assertTrue(mon_first.frame_valid)

        # 跨段：绝对 tick 变小也不能算倒退
        self.assertEqual(monitor.begin_segment(), 1)
        seg_first = monitor.observe(
            parse_small_tick(500, layout=ts_layout, segment=1)
        )
        self.assertIsNone(seg_first.frame_interval_ticks)
        self.assertTrue(seg_first.frame_valid)
        self.assertFalse(seg_first.clock_regressed_flag)
        self.assertEqual(seg_first.segment, 1)

        # 旧模式帧后再回到时间戳：不跨模式/跨布局算间隔
        legacy = ct.parse_frame(
            bytes(SMALL_PIXEL_BYTES),
            legacy_layout,
            mode="legacy",
            frame_index=2,
            segment=1,
        )
        legacy_timing = monitor.observe(legacy)
        self.assertTrue(legacy_timing.frame_valid)
        self.assertIsNone(legacy_timing.frame_interval_ticks)
        self.assertIn(ct.FLAG_LEGACY, legacy_timing.flags)
        after_legacy = monitor.observe(
            parse_small_tick(999999, layout=ts_layout, frame_index=3, segment=1)
        )
        self.assertIsNone(after_legacy.frame_interval_ticks)
        self.assertTrue(after_legacy.frame_valid)
        self.assertFalse(after_legacy.dropped_frame_flag)

    def test_csv_row_and_json_dict_keep_ticks_lossless(self):
        tick = (1 << 63) + 123456789
        parsed = parse_small_tick(tick, host=None)
        timing = ct.FrameTimingMonitor().observe(parsed)
        row = timing.to_row()
        self.assertEqual(row["camera_timestamp_ticks"], str(tick))
        self.assertEqual(row["camera_timestamp_frequency"], "40000000")
        self.assertEqual(row["camera_timestamp_s"], repr(tick / 40_000_000))
        self.assertEqual(row["frame_interval_ticks"], "")
        self.assertEqual(row["frame_interval_s"], "")
        self.assertEqual(row["host_perf_counter_ns"], "")
        self.assertEqual(row["timestamp_valid"], "True")
        self.assertEqual(row["frame_valid"], "True")
        self.assertEqual(row["flags"], "")
        self.assertEqual(row["mode"], "camera_timestamp")
        data = timing.as_dict()
        self.assertEqual(data["camera_timestamp_ticks"], tick)
        self.assertEqual(
            data["camera_timestamp_ticks_decimal"], str(tick)
        )
        self.assertEqual(data["host_perf_counter_ns"], None)

        # 异常行：flags 以分号连接，负间隔保留
        layout = small_layout()
        monitor = ct.FrameTimingMonitor()
        monitor.observe(parse_small_tick(1000, layout=layout, host=1))
        bad = monitor.observe(parse_small_tick(900, layout=layout, host=2))
        row_bad = bad.to_row()
        self.assertEqual(row_bad["frame_interval_ticks"], "-100")
        self.assertEqual(row_bad["clock_regressed_flag"], "True")
        self.assertEqual(
            row_bad["flags"],
            "clock_regressed;dropped_frames_suspected",
        )
        self.assertEqual(row_bad["host_interval_ns"], "1")

    def test_monitor_validation_errors(self):
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.FrameTimingMonitor(drop_factor=1.0)
        self.assertEqual(cm.exception.code, "INVALID_THRESHOLD")
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.FrameTimingMonitor(short_factor=1.5)
        self.assertEqual(cm.exception.code, "INVALID_THRESHOLD")
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.FrameTimingMonitor(expected_clock_hz=0)
        self.assertEqual(cm.exception.code, "INVALID_CLOCK_FREQUENCY")
        with self.assertRaises(ct.CameraTimestampError) as cm:
            ct.FrameTimingMonitor().observe("not a frame")
        self.assertEqual(cm.exception.code, "INVALID_FRAME")


class ScriptedSource:
    """测试用可注入帧源（只实现协议，不继承任何类）。"""

    def __init__(self, raws):
        self._raws = list(raws)
        self.index = 0

    def read_raw_frame(self):
        if self.index >= len(self._raws):
            raise EOFError("scripted source exhausted")
        item = self._raws[self.index]
        self.index += 1
        return item


class TestReaderAndMock(unittest.TestCase):
    def test_mock_timestamp_reader_pipeline(self):
        layout = small_layout()
        mock = ct.MockCamera(
            layout,
            mode="camera_timestamp",
            ticks=[1000, 41000, 81000],
            host_perf_counter_ns=[100, 250, 900],
            image_factory=lambda i: bytes([i + 1]) * SMALL_PIXEL_BYTES,
            frame_info=None,
        )
        self.assertEqual(mock.frame_count, 3)
        self.assertTrue(isinstance(mock, ct.CameraFrameSource))
        reader = ct.CameraTimestampReader(
            mock, layout, mode="camera_timestamp", expected_clock_hz=40_000_000
        )
        frames = [reader.read_frame() for _ in range(3)]
        self.assertEqual(reader.receive_index, 3)
        self.assertEqual(mock.remaining, 0)
        for i, frame in enumerate(frames):
            self.assertEqual(frame.frame_index, i)
            self.assertEqual(frame.image, bytes([i + 1]) * SMALL_PIXEL_BYTES)
            self.assertEqual(frame.camera_timestamp_ticks, [1000, 41000, 81000][i])
            self.assertEqual(frame.timing.frame_interval_ticks, [None, 40000, 40000][i])
            self.assertEqual(frame.timing.host_perf_counter_ns, [100, 250, 900][i])
            self.assertEqual(frame.timing.segment, 0)
            self.assertTrue(frame.timing.frame_valid)
            self.assertEqual(frame.timing.flags, ())
            self.assertIsNotNone(frame.metadata)
        self.assertEqual(
            [f.timing.host_interval_ns for f in frames], [None, 150, 650]
        )
        self.assertEqual(
            frames[1].timing.camera_timestamp_s, 41000 / 40_000_000
        )
        with self.assertRaises(EOFError):
            reader.read_frame()
        self.assertEqual(reader.receive_index, 3)

    def test_mock_timestamp_reader_with_extra_variable_chunk(self):
        # 64 图像 + 8(CID0头) + 16(CID1) + 11(未知 CID 99, 3B payload) + 16(CID7)
        frame_size = 64 + 8 + 16 + (3 + 8) + 16
        layout = small_layout(image_size_bytes=frame_size)
        mock = ct.MockCamera(
            layout,
            mode="camera_timestamp",
            ticks=[42],
            host_perf_counter_ns=[7],
            extra_chunks=((99, b"abc"),),
        )
        reader = ct.CameraTimestampReader(mock, layout, mode="camera_timestamp")
        frame = reader.read_frame()
        self.assertEqual(frame.camera_timestamp_ticks, 42)
        self.assertEqual(
            [c.cid for c in frame.metadata.chunks], [0, 1, 99, 7]
        )
        self.assertEqual(
            frame.metadata.payload_of(frame.metadata.chunks[2]), b"abc"
        )

    def test_mock_legacy_reader_and_default_host_generation(self):
        layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        mock = ct.MockCamera(
            layout,
            mode="legacy",
            frame_count=3,
            host_start_ns=1000,
            host_step_ns=7000,
            image_factory=lambda i: bytes([0xA0 + i]) * SMALL_PIXEL_BYTES,
        )
        reader = ct.CameraTimestampReader(mock, layout, mode="legacy")
        frames = [reader.read_frame() for _ in range(3)]
        self.assertEqual([f.frame_index for f in frames], [0, 1, 2])
        self.assertEqual(
            [f.image[0] for f in frames], [0xA0, 0xA1, 0xA2]
        )
        self.assertEqual(
            [f.timing.host_perf_counter_ns for f in frames],
            [1000, 8000, 15000],
        )
        self.assertEqual(
            [f.timing.host_interval_ns for f in frames], [None, 7000, 7000]
        )
        for frame in frames:
            self.assertIsNone(frame.camera_timestamp_ticks)
            self.assertIsNone(frame.timing.frame_interval_s)
            self.assertFalse(frame.timing.timestamp_valid)
            self.assertTrue(frame.timing.frame_valid)
            self.assertEqual(frame.timing.flags, (ct.FLAG_LEGACY,))
            self.assertIsNone(frame.metadata)
            self.assertIs(frame.timing.mode, ct.SyncMode.LEGACY)

    def test_reader_corrupt_frame_consumes_index_and_preserves_gap(self):
        layout = small_layout()
        good_a = ct.build_sdk3_frame(
            bytes([1]) * 64, timestamp_ticks=1000, frame_info=None
        )
        corrupt = good_a[:-3]  # 长度不对
        good_b = ct.build_sdk3_frame(
            bytes([2]) * 64, timestamp_ticks=81000, frame_info=None
        )
        source = ScriptedSource(
            [
                ct.RawFrame(good_a, 100),
                ct.RawFrame(corrupt, 200),
                ct.RawFrame(good_b, 300),
            ]
        )
        reader = ct.CameraTimestampReader(source, layout, mode="camera_timestamp")
        first = reader.read_frame()
        self.assertEqual(first.frame_index, 0)
        with self.assertRaises(ct.MetadataFormatError) as cm:
            reader.read_frame()
        self.assertEqual(cm.exception.code, "BUFFER_SIZE_MISMATCH")
        self.assertEqual(cm.exception.frame_index, 1)
        self.assertEqual(reader.receive_index, 2)
        third = reader.read_frame()
        self.assertEqual(third.frame_index, 2)
        self.assertEqual(third.camera_timestamp_ticks, 81000)
        # 上一有效帧是 1000，缺口跨越了一个被损坏帧
        self.assertEqual(third.timing.frame_interval_ticks, 80000)
        self.assertTrue(third.timing.dropped_frame_flag)
        self.assertTrue(third.timing.frame_valid)  # 时间戳本身仍有效
        self.assertEqual(third.timing.host_interval_ns, 200)

    def test_reader_segment_and_mode_switch_keeps_receive_order(self):
        ts_layout = small_layout()
        legacy_layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        ts_a1 = ct.build_sdk3_frame(
            bytes(64), timestamp_ticks=1000, frame_info=None
        )
        ts_a2 = ct.build_sdk3_frame(
            bytes(64), timestamp_ticks=41000, frame_info=None
        )
        legacy_frame = bytes([0x55]) * SMALL_PIXEL_BYTES
        ts_newseg = ct.build_sdk3_frame(
            bytes(64), timestamp_ticks=500, frame_info=None
        )
        source = ScriptedSource(
            [
                ct.RawFrame(ts_a1, 10),
                ct.RawFrame(ts_a2, 20),
                ct.RawFrame(legacy_frame, 30),
                ct.RawFrame(ts_newseg, 40),
            ]
        )
        reader = ct.CameraTimestampReader(source, ts_layout, mode="camera_timestamp")
        a1 = reader.read_frame()
        a2 = reader.read_frame()
        self.assertEqual(a2.timing.frame_interval_ticks, 40000)
        self.assertEqual(reader.segment, 0)

        seg = reader.begin_segment(
            layout=legacy_layout, mode="legacy", segment=1
        )
        self.assertEqual(seg, 1)
        legacy = reader.read_frame()
        self.assertEqual(legacy.frame_index, 2)
        self.assertEqual(legacy.timing.segment, 1)
        self.assertTrue(legacy.timing.frame_valid)
        self.assertIsNone(legacy.camera_timestamp_ticks)

        seg2 = reader.begin_segment(layout=ts_layout, mode="camera_timestamp")
        self.assertEqual(seg2, 2)
        new_seg = reader.read_frame()
        self.assertEqual(new_seg.frame_index, 3)
        self.assertEqual(new_seg.timing.segment, 2)
        # 新段首帧不因段间绝对 tick 变化而算倒退/丢帧
        self.assertIsNone(new_seg.timing.frame_interval_ticks)
        self.assertTrue(new_seg.timing.frame_valid)
        self.assertFalse(new_seg.timing.dropped_frame_flag)
        self.assertIsNone(new_seg.timing.host_interval_ns)

    def test_rawframe_release_runs_after_copy_and_on_parse_failure(self):
        layout = small_layout()
        raw_bytes = bytearray(
            ct.build_sdk3_frame(
                bytes([0xAB]) * SMALL_PIXEL_BYTES,
                timestamp_ticks=1000,
                frame_info=None,
            )
        )
        expected = bytes([0xAB]) * SMALL_PIXEL_BYTES
        released = []

        def release():
            released.append("release")
            # 模拟归还 SDK 缓冲区后内容被复用/改写
            raw_bytes[:] = bytes(len(raw_bytes))

        source = ScriptedSource([ct.RawFrame(raw_bytes, 5, release=release)])
        reader = ct.CameraTimestampReader(
            source, layout, mode="camera_timestamp"
        )
        frame = reader.read_frame()
        self.assertEqual(released, ["release"])
        self.assertEqual(frame.image, expected)
        self.assertEqual(frame.camera_timestamp_ticks, 1000)

        # 解析失败也要归还缓冲区，并保留失败的接收序号
        bad_bytes = bytearray(b"x" * 10)
        released_bad = []
        source_bad = ScriptedSource(
            [
                ct.RawFrame(
                    bad_bytes, 6, release=lambda: released_bad.append("r")
                )
            ]
        )
        reader_bad = ct.CameraTimestampReader(
            source_bad, layout, mode="camera_timestamp"
        )
        with self.assertRaises(ct.MetadataFormatError) as cm:
            reader_bad.read_frame()
        self.assertEqual(cm.exception.code, "BUFFER_SIZE_MISMATCH")
        self.assertEqual(cm.exception.frame_index, 0)
        self.assertEqual(released_bad, ["r"])

        # 带 release 回调时禁止 copy_image=False，避免返回失效视图
        released_nocopy = []
        source_nocopy = ScriptedSource(
            [
                ct.RawFrame(
                    bytearray(
                        ct.build_sdk3_frame(
                            bytes(64),
                            timestamp_ticks=1,
                            frame_info=None,
                        )
                    ),
                    7,
                    release=lambda: released_nocopy.append("r"),
                )
            ]
        )
        reader_nocopy = ct.CameraTimestampReader(
            source_nocopy,
            layout,
            mode="camera_timestamp",
            copy_image=False,
        )
        with self.assertRaises(ct.ConfigurationError) as cm:
            reader_nocopy.read_frame()
        self.assertEqual(cm.exception.code, "RELEASE_REQUIRES_COPY")
        self.assertEqual(released_nocopy, ["r"])

    def test_reader_configuration_rejections(self):
        def make_reader(layout, **kwargs):
            source = ScriptedSource([])
            return ct.CameraTimestampReader(source, layout, **kwargs)

        with self.assertRaises(ct.MetadataFormatError) as cm:
            make_reader(
                small_layout(image_size_bytes=SMALL_PIXEL_BYTES),
                mode="camera_timestamp",
            )
        self.assertEqual(cm.exception.code, "METADATA_ABSENT")

        base = dict(
            width=8,
            height=4,
            stride_bytes=16,
            image_size_bytes=88,
            clock_hz=None,
            nominal_period_s=0.001,
        )
        with self.assertRaises(ct.ConfigurationError) as cm:
            make_reader(ct.CameraFrameLayout(**base), mode="camera_timestamp")
        self.assertEqual(cm.exception.code, "CLOCK_FREQUENCY_MISSING")

        no_period = dict(base)
        no_period["clock_hz"] = 40_000_000
        no_period["nominal_period_s"] = None
        with self.assertRaises(ct.ConfigurationError) as cm:
            make_reader(
                ct.CameraFrameLayout(**no_period), mode="camera_timestamp"
            )
        self.assertEqual(cm.exception.code, "FRAME_PERIOD_MISSING")

        with self.assertRaises(ct.ConfigurationError) as cm:
            make_reader(
                small_layout(), mode="camera_timestamp", expected_clock_hz=30_000_000
            )
        self.assertEqual(cm.exception.code, "CLOCK_FREQUENCY_MISMATCH")

        with self.assertRaises(ct.ConfigurationError) as cm:
            make_reader(small_layout(), mode="legacy")
        self.assertEqual(cm.exception.code, "LAYOUT_MODE_MISMATCH")

        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.CameraTimestampReader(
                None, small_layout(), mode="camera_timestamp"
            )
        self.assertEqual(cm.exception.code, "INVALID_CAMERA_SOURCE")

        # begin_segment 同样拒绝缺失名义周期的时间戳配置
        reader = make_reader(small_layout(), mode="camera_timestamp")
        with self.assertRaises(ct.ConfigurationError) as cm:
            reader.begin_segment(
                layout=ct.CameraFrameLayout(**no_period),
                mode="camera_timestamp",
            )
        self.assertEqual(cm.exception.code, "FRAME_PERIOD_MISSING")

    def test_mock_validation_errors(self):
        layout = small_layout()
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.MockCamera(layout, mode="camera_timestamp")
        self.assertEqual(cm.exception.code, "MOCK_TICKS_REQUIRED")
        with self.assertRaises(ct.CameraTimestampError) as cm:
            ct.MockCamera(layout, mode="camera_timestamp", ticks=[1 << 64])
        self.assertEqual(cm.exception.code, "INVALID_TIMESTAMP_TICKS")
        legacy_layout = small_layout(image_size_bytes=SMALL_PIXEL_BYTES)
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.MockCamera(legacy_layout, mode="legacy", ticks=[1])
        self.assertEqual(cm.exception.code, "MOCK_TICKS_FORBIDDEN")
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.MockCamera(legacy_layout, mode="legacy")
        self.assertEqual(cm.exception.code, "MOCK_FRAME_COUNT_MISSING")
        with self.assertRaises(ct.ConfigurationError) as cm:
            ct.MockCamera(
                layout,
                mode="camera_timestamp",
                ticks=[1],
                extra_chunks=((0, b"x"),),
            )
        self.assertEqual(cm.exception.code, "INVALID_EXTRA_CHUNK")


if __name__ == "__main__":
    unittest.main()
