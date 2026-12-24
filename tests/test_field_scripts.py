import sys
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np

APP_DIR = Path(__file__).resolve().parents[1] / "app"
TOOLS_DIR = APP_DIR / "tools"
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from laser_camera_field_common import frame_row  # noqa: E402
from global_formal_param_check import timing_validation  # noqa: E402
import darkfield_recovery_test  # noqa: E402
import global_formal_param_check  # noqa: E402
import post_off_frame_stats  # noqa: E402


class FieldScriptHelperTests(unittest.TestCase):
    def test_frame_row_is_scalar_only_and_keeps_timing(self):
        image = np.array([[0, 500], [1000, 55000]], dtype=np.uint16)
        camera = types.SimpleNamespace(last_timing={
            "frame_index": 7,
            "camera_timestamp_ticks": 123456,
            "camera_timestamp_frequency": 1e9,
            "camera_timestamp_s": 0.000123456,
            "exposure_time_actual_s": 0.001,
            "frame_interval_s": 0.04,
            "frame_valid": True,
            "dropped_frame_flag": False,
            "segment": 0,
        })
        row = frame_row(camera, image, phase="test", host_monotonic_ns=99)
        self.assertEqual(row["frame_index"], 7)
        self.assertEqual(row["camera_timestamp_ticks"], 123456)
        self.assertEqual(row["phase"], "test")
        self.assertEqual(row["host_monotonic_ns"], 99)
        self.assertEqual(row["pixel_mean"], 14125.0)
        self.assertEqual(row["pixel_max"], 55000)
        self.assertEqual(row["count_ge_55000"], 1)
        self.assertNotIn("image", row)
        self.assertTrue(all(not hasattr(v, "shape") for v in row.values()))

    def test_timing_validation_accepts_even_period_and_flags_missing_ticks(self):
        period_s = 0.01173
        rows = [
            {
                "frame_index": i,
                "camera_timestamp_ticks": int(round(i * period_s * 1e9)),
                "camera_timestamp_frequency": 1e9,
            }
            for i in range(5)
        ]
        result = timing_validation(rows, period_s)
        self.assertEqual(result["interval_failure_count"], 0)
        self.assertAlmostEqual(result["interval_avg_s"], period_s, places=12)
        rows[2]["camera_timestamp_ticks"] = None
        bad = timing_validation(rows, period_s)
        self.assertGreater(bad["interval_failure_count"], 0)

    def test_dry_run_entrypoints_do_not_create_output_or_open_hardware(self):
        with tempfile.TemporaryDirectory() as tmp:
            targets = [
                Path(tmp) / "post",
                Path(tmp) / "dark",
                Path(tmp) / "global",
            ]
            self.assertEqual(
                post_off_frame_stats.main(["--out", str(targets[0]), "--power", "80"]),
                0,
            )
            self.assertEqual(
                darkfield_recovery_test.main(["--out", str(targets[1]), "--power", "80"]),
                0,
            )
            self.assertEqual(
                global_formal_param_check.main(["--out", str(targets[2])]),
                0,
            )
            for target in targets:
                self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
