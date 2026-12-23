import csv
import json
import tempfile
import unittest
from pathlib import Path

import h5py
import numpy as np

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from tools.camera_timestamp_field_test import capture_camera_only, exit_code_for_result


class FakeCamera:
    def __init__(self, fail_at=None):
        self.fail_at = fail_at
        self.metadata_enabled = False
        self.last_timing = None
        self.i = 0
        self.stopped = False
        self.exposure = 0.01
        self.period = 0.01173

    def metadata_info(self):
        return {
            "metadata_enabled_readback": self.metadata_enabled,
            "metadata_timestamp_readback": self.metadata_enabled,
            "timestamp_clock_frequency_hz": 40_000_000,
            "frame_period_actual_s": self.period,
            "exposure_time_readback_s": self.exposure,
        }

    def set_metadata_enabled(self, enabled):
        self.metadata_enabled = bool(enabled)
        return self.metadata_info()

    def shutter_mode(self):
        return "Global"

    def set_shutter_mode(self, mode):
        if str(mode).lower() != "global":
            raise ValueError("only Global supported")
        self.shutter = "Global"
        return "Global"

    def set_roi(self, width, height, off_x=0, off_y=0):
        return {"width": width, "height": height, "x0": 0, "y0": 0}

    def set_ex_time(self, s):
        self.exposure = s

    def set_frame_period(self, s):
        self.period = s
        return s
    def reset_timing_session(self):
        self.i = 0

    def set_trigger_mode(self, mode):
        self.mode = mode

    def get_frame_period(self):
        return self.period

    def stop_acquisition(self):
        self.stopped = True

    def read_newest_image(self):
        if self.fail_at is not None and self.i == self.fail_at:
            raise RuntimeError("simulated read error")
        i = self.i
        self.i += 1
        self.last_timing = {
            "frame_index": i,
            "camera_timestamp_ticks": (1 << 63) + i * 469000,
            "camera_timestamp_frequency": 40_000_000.0,
            "host_perf_counter_ns": 1_000_000_000 + i * 11_730_000,
            "exposure_time_actual_s": self.exposure,
            "frame_valid": True,
            "dropped_frame_flag": False,
            "segment": 0,
        }
        return (np.arange(8, dtype="<u2").reshape(2, 4) + i).astype(np.uint16)


class CameraOnlyFieldEntryTests(unittest.TestCase):
    def test_camera_only_samples_and_sync_files(self):
        with tempfile.TemporaryDirectory() as d:
            cam = FakeCamera()
            out = Path(d) / "field"
            summary = capture_camera_only(
                cam, out, frames=5, period_ms=11.73, exposure_ms=0.4,
                width=4, height=2, sample_count=2,
            )
            self.assertEqual(summary["received_frames"], 5)
            self.assertEqual(summary["saved_frames"], 2)
            self.assertEqual(summary["errors"], [])
            self.assertTrue(cam.metadata_enabled)
            self.assertTrue(cam.stopped)
            self.assertAlmostEqual(
                summary["camera_info_initial"]["exposure_time_readback_s"], 0.01
            )
            self.assertAlmostEqual(
                summary["camera_info_configured"]["exposure_time_readback_s"], 0.0004
            )
            self.assertTrue(summary["validation_passed"])
            with h5py.File(out / "samples.h5", "r") as f:
                self.assertEqual(f["data"].shape, (2, 2, 4))
                self.assertEqual(f["camera_timestamp_ticks"].dtype, np.uint64)
                configured = json.loads(f.attrs["camera_metadata"])
                initial = json.loads(f.attrs["camera_metadata_initial"])
                self.assertAlmostEqual(configured["exposure_time_readback_s"], 0.0004)
                self.assertAlmostEqual(initial["exposure_time_readback_s"], 0.01)
            rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[0]["camera_timestamp_ticks"], str((1 << 63)))
            self.assertEqual(rows[0]["saved_index"], "0")
            self.assertEqual(rows[1]["saved_index"], "")
            self.assertEqual(rows[2]["saved_index"], "1")
            # camera-only mode has no valid latch pairing
            map_rows = list(csv.DictReader((out / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertTrue(all(r["match_valid"] == "False" for r in map_rows))
            self.assertTrue((out / "xps_external_latch.csv").is_file())
            cfg = json.loads((out / "acquisition_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["sync_mode"], "camera_timestamp")
            self.assertEqual(cfg["field_test_entry"], "camera_only_no_xps_no_motion")

    def test_camera_only_save_all(self):
        with tempfile.TemporaryDirectory() as d:
            cam = FakeCamera()
            out = Path(d) / "field_all"
            summary = capture_camera_only(
                cam, out, frames=3, width=4, height=2, save_h5_all=True,
            )
            self.assertEqual(summary["saved_frames"], 3)
            with h5py.File(out / "camera_only_test.h5", "r") as f:
                self.assertEqual(f["data"].shape, (3, 2, 4))
                configured = json.loads(f.attrs["camera_metadata"])
                initial = json.loads(f.attrs["camera_metadata_initial"])
                self.assertAlmostEqual(configured["exposure_time_readback_s"], 0.0004)
                self.assertAlmostEqual(initial["exposure_time_readback_s"], 0.01)
            self.assertTrue(summary["validation_passed"])
            rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual([r["saved_index"] for r in rows], ["0", "1", "2"])

    def test_camera_only_timing_only_has_no_h5_and_reports_continuity(self):
        with tempfile.TemporaryDirectory() as d:
            cam = FakeCamera()
            out = Path(d) / "timing"
            summary = capture_camera_only(
                cam, out, frames=4, width=4, height=2, timing_only=True,
            )
            self.assertTrue(summary["timing_only"])
            self.assertEqual(summary["saved_frames"], 0)
            self.assertIsNone(summary["h5_file"])
            self.assertFalse((out / "samples.h5").exists())
            self.assertTrue(summary["timestamp_continuity_ok"])
            self.assertEqual(summary["shutter_mode"], "Global")
            self.assertEqual(summary["errors"], [])
            self.assertTrue(summary["validation_passed"])

    def test_duplicate_timestamp_is_validation_failure_not_success(self):
        class DupCamera(FakeCamera):
            def read_newest_image(self):
                img = super().read_newest_image()
                if self.i == 2:
                    self.last_timing["camera_timestamp_ticks"] -= 469000
                return img
        with tempfile.TemporaryDirectory() as d:
            cam = DupCamera()
            out = Path(d) / "dup"
            summary = capture_camera_only(cam, out, frames=3, width=4, height=2)
            self.assertTrue(summary["completed"])
            self.assertFalse(summary["timestamp_continuity_ok"])
            self.assertFalse(summary["validation_passed"])
            self.assertIn("timestamp_continuity_ok", summary["validation_failures"])
            self.assertEqual(summary["errors"], [])
            self.assertEqual(exit_code_for_result(summary), 2)

    def test_period_two_sided_bias_and_segment_coverage_fail_validation(self):
        class HalfPeriodCamera(FakeCamera):
            def read_newest_image(self):
                img = super().read_newest_image()
                self.last_timing["camera_timestamp_ticks"] = (
                    (1 << 63) + (self.i - 1) * 234600
                )
                return img
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                HalfPeriodCamera(), Path(d) / "half", frames=5,
                period_ms=11.73, exposure_ms=0.4, width=4, height=2,
                timing_only=True,
            )
            self.assertEqual(summary["tick_interval_s"]["n"], 4)
            self.assertAlmostEqual(
                summary["tick_interval_s"]["median"], 0.005865, places=7
            )
            self.assertFalse(summary["validation_passed"])
            self.assertFalse(summary["timestamp_continuity_ok"])
            self.assertTrue(
                summary["validation_checks"]["timestamp_interval_coverage"]
            )
            self.assertTrue(summary["timestamp_frequency_ok"])
            self.assertIn("timestamp_continuity_ok", summary["validation_failures"])
            self.assertGreater(summary["max_interval_deviation_s"], 0.005)

        class SegmentCamera(FakeCamera):
            def read_newest_image(self):
                img = super().read_newest_image()
                self.last_timing["segment"] = self.i
                return img
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                SegmentCamera(), Path(d) / "seg", frames=5,
                period_ms=11.73, exposure_ms=0.4, width=4, height=2,
                timing_only=True,
            )
            self.assertEqual(summary["tick_interval_s"]["n"], 0)
            self.assertEqual(summary["interval_count_expected"], 4)
            self.assertEqual(summary["interval_count_comparable"], 0)
            self.assertFalse(summary["validation_passed"])
            self.assertFalse(summary["timestamp_continuity_ok"])
            self.assertIn("timestamp_interval_coverage", summary["validation_failures"])
            self.assertIn("timestamp_continuity_ok", summary["validation_failures"])

        class BadFrequencyCamera(FakeCamera):
            def read_newest_image(self):
                img = super().read_newest_image()
                if self.i == 2:
                    self.last_timing["camera_timestamp_frequency"] = 80_000_000.0
                return img
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                BadFrequencyCamera(), Path(d) / "freq", frames=5,
                period_ms=11.73, exposure_ms=0.4, width=4, height=2,
                timing_only=True,
            )
            self.assertFalse(summary["timestamp_frequency_ok"])
            self.assertFalse(summary["validation_passed"])
            self.assertIn("timestamp_frequency_ok", summary["validation_failures"])

    def test_wrong_image_shape_and_roi_readback_are_reported(self):
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                FakeCamera(), Path(d) / "wrong_shape", frames=5,
                period_ms=11.73, exposure_ms=0.4, width=1024, height=1024,
                timing_only=True,
            )
            self.assertEqual(summary["image_shape"], [2, 4])
            self.assertFalse(summary["image_shape_ok"])
            self.assertFalse(summary["validation_passed"])
            self.assertTrue(any("unexpected frame shape" in e for e in summary["errors"]))

        class ShrunkRoiCamera(FakeCamera):
            def set_roi(self, width, height, off_x=0, off_y=0):
                return {"width": 2, "height": 2, "x0": 0, "y0": 0}
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                ShrunkRoiCamera(), Path(d) / "bad_roi", frames=3,
                period_ms=11.73, exposure_ms=0.4, width=4, height=2,
                timing_only=True,
            )
            self.assertFalse(summary["roi_readback_ok"])
            self.assertTrue(any("roi_readback_mismatch" in e for e in summary["errors"]))
            self.assertFalse(summary["validation_passed"])

        class CenteredRoiCamera(FakeCamera):
            def info(self):
                return {"width": 2560, "height": 2160}
            def set_roi(self, width, height, off_x=0, off_y=0):
                return {"width": width, "height": height, "x0": 1278, "y0": 1079}
        with tempfile.TemporaryDirectory() as d:
            summary = capture_camera_only(
                CenteredRoiCamera(), Path(d) / "centered", frames=3,
                period_ms=11.73, exposure_ms=0.4, width=4, height=2,
                timing_only=True,
            )
            self.assertTrue(summary["roi_readback_ok"])
            self.assertTrue(summary["validation_passed"], summary["validation_failures"])

    def test_camera_only_bad_shutter_fails_before_capture(self):
        class RollingCamera(FakeCamera):
            def set_shutter_mode(self, mode):
                return "Rolling"
            def shutter_mode(self):
                return "Rolling"
        with tempfile.TemporaryDirectory() as d:
            cam = RollingCamera()
            out = Path(d) / "bad_shutter"
            with self.assertRaises(RuntimeError):
                capture_camera_only(cam, out, frames=4, width=4, height=2, timing_only=True)
            self.assertFalse((out / "capture_summary.json").exists())

    def test_camera_only_partial_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            cam = FakeCamera(fail_at=2)
            out = Path(d) / "field_fail"
            summary = capture_camera_only(cam, out, frames=5, width=4, height=2)
            self.assertEqual(summary["received_frames"], 2)
            self.assertTrue(any("capture_frame_2" in e for e in summary["errors"]))
            self.assertTrue((out / "capture_summary.json").is_file())
            self.assertTrue((out / "sync_quality_report.json").is_file())


if __name__ == "__main__":
    unittest.main()
