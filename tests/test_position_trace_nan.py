"""position_trace 窗口统计：曝光窗样本不足时不得抛 RuntimeWarning。"""

from __future__ import annotations

import sys
import unittest
import warnings
from pathlib import Path

import numpy as np

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from position_trace import PositionTraceRecorder  # noqa: E402


def _record(exposure_s: float, frames: int = 8) -> PositionTraceRecorder:
    rec = PositionTraceRecorder(motion=None, fly_axis=1, pixel_size_mm=0.0065)
    rec.available = True
    rec.source = "xps_gathering"
    rec.t0_mono = 0.0
    rec.divisor = 5
    period = 0.078
    marks = []
    for i in range(frames):
        t = 0.05 + i * period
        marks.append((t, exposure_s, float("nan"), 0.1 * t, 0.2 * t, i))
    rec._frame_marks = marks
    return rec


def _trace():
    t = np.arange(0.0, 2.0, 0.0005)  # 2 kHz
    cur = np.column_stack([0.1 * t, 0.2 * t])
    return t, cur, cur.copy()


class WindowStatsTest(unittest.TestCase):
    def test_short_exposure_all_nan_is_quiet(self):
        """25 µs 曝光相对 2 kHz 轨迹太短：统计量 NaN，但不报警告。"""
        rec = _record(25e-6)
        t, cur, cmd = _trace()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = rec._finalize(t, cur, cmd, 2000.0, "xps_gathering")
        attrs = result["attrs"]
        self.assertTrue(np.isnan(attrs["median_window_speed_mm_s"]))
        self.assertEqual(attrs["window_stats_valid_frames"], 0)
        self.assertIn("不足", attrs["window_stats_note"])

    def test_long_exposure_computes_speed(self):
        """5 ms 曝光、2 kHz 轨迹：窗口内有足够样本，统计量有效。"""
        rec = _record(5e-3)
        t, cur, cmd = _trace()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = rec._finalize(t, cur, cmd, 2000.0, "xps_gathering")
        attrs = result["attrs"]
        self.assertGreater(attrs["window_stats_valid_frames"], 0)
        self.assertTrue(np.isfinite(attrs["median_window_speed_mm_s"]))
        self.assertEqual(attrs["window_stats_note"], "")


if __name__ == "__main__":
    unittest.main()
