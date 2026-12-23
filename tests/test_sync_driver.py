import ctypes
import unittest

import numpy as np

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from hardware.Andor.andor_camera import AndorCamera
from sync.camera_timestamp import build_sdk3_frame


def make_camera():
    c = object.__new__(AndorCamera)
    c._width = 4
    c._height = 2
    c._stride = 8
    c._received = 0
    c._prev_ticks = None
    c._segment = 0
    c._timing_hz = 40_000_000.0
    c._timing_period = 0.011725
    c._timing_exposure = 0.0004
    c._trigger_mode = "continuous"
    c._wait_host_ns = 123
    c.last_timing = None
    c.timing_log = []
    c._metadata_enabled = True
    c._enum_current = lambda f: "Mono16"
    return c


def ptr(array):
    return ctypes.cast(array.ctypes.data, ctypes.POINTER(ctypes.c_ubyte))


class AndorDriverSyncTests(unittest.TestCase):
    def test_legacy_decode_unchanged(self):
        c = make_camera()
        c._metadata_enabled = False
        image = np.arange(8, dtype="<u2").reshape(2, 4)
        raw = np.frombuffer(image.tobytes(), dtype=np.uint8)
        out = c._decode(ptr(raw), raw.nbytes)
        self.assertTrue(np.array_equal(out, image))
        self.assertIsNone(c.last_timing)

    def test_metadata_decode_preserves_uint64_and_pixels(self):
        c = make_camera()
        image = np.arange(8, dtype="<u2").reshape(2, 4)
        tick = (1 << 63) + 12345
        frame = build_sdk3_frame(
            image.tobytes(), timestamp_ticks=tick, frame_info=None
        )
        raw = np.frombuffer(frame, dtype=np.uint8)
        c._buffer_size = len(frame)
        out = c._decode_with_metadata(ptr(raw), len(frame))
        self.assertTrue(np.array_equal(out, image))
        self.assertEqual(c.last_timing["camera_timestamp_ticks"], tick)
        self.assertEqual(c.last_timing["camera_timestamp_ticks_str"], str(tick))
        self.assertEqual(c.timing_log[0]["camera_timestamp_ticks"], tick)
        self.assertEqual(c.last_timing["frame_valid"], True)

    def test_metadata_corrupt_tail_raises(self):
        c = make_camera()
        image = np.arange(8, dtype="<u2").reshape(2, 4)
        frame = bytearray(build_sdk3_frame(image.tobytes(), timestamp_ticks=1))
        frame[-1] ^= 0xFF
        raw = np.frombuffer(bytes(frame), dtype=np.uint8)
        c._buffer_size = len(frame)
        with self.assertRaises(Exception):
            c._decode_with_metadata(ptr(raw), len(frame))

    def test_set_metadata_cycle_and_readbacks(self):
        c = object.__new__(AndorCamera)
        vals = {"MetadataEnable": False, "MetadataTimestamp": False}
        c.is_grabbing = True
        c._metadata_enabled = False
        c._received = 5
        c._segment = 3
        c._prev_ticks = 99
        c.last_timing = {}
        c._width = 4
        c._height = 2
        c._stride = 8
        c._buffer_size = 16
        c._trigger_mode = "continuous"
        c._timing_hz = None
        c._timing_exposure = None
        c._timing_period = None
        c.timing_log = []
        stops, starts = [], []
        c._is_implemented = lambda f: True
        c._stop_quietly = lambda: (stops.append(1), setattr(c, "is_grabbing", False))
        c.start_acquisition = lambda: (starts.append(1), setattr(c, "is_grabbing", True))
        c._set_bool = lambda f, v: vals.__setitem__(f, bool(v))
        c._get_bool = lambda f: vals.get(f, False)
        c._get_int = lambda f: 40_000_000 if f == "TimestampClockFrequency" else 40
        c._get_float = lambda f: 0.0004 if f == "ExposureTime" else 85.0
        c._refresh_geometry = lambda: setattr(c, "_buffer_size", 40)

        info = c.set_metadata_enabled(True)
        self.assertTrue(c._metadata_enabled)
        self.assertEqual(c._timing_hz, 40_000_000.0)
        self.assertTrue(info["metadata_enabled_readback"])
        self.assertEqual(stops, [1])
        self.assertEqual(starts, [1])
        info2 = c.set_metadata_enabled(False)
        self.assertFalse(c._metadata_enabled)
        self.assertFalse(info2["metadata_enabled_readback"])
        self.assertEqual(stops, [1, 1])
        self.assertEqual(starts, [1, 1])


if __name__ == "__main__":
    unittest.main()
