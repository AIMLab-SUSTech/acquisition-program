import contextlib
import csv
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

APP_DIR = Path(__file__).resolve().parents[1] / "app"
TOOLS_DIR = APP_DIR / "tools"
DATA_DIR = Path(__file__).resolve().parent / "fixtures"
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import global_formal_param_check as g  # noqa: E402
import hardware.Andor.andor_camera as andor_module  # noqa: E402
import laser_camera_field_common as common  # noqa: E402
from hardware.Andor.andor_camera import AndorCamera, AndorStreamTimeout  # noqa: E402


def make_rows(n, *, segments=None, frame_indices=None, tick_sequence=None):
    rows = []
    for i in range(n):
        idx = i if frame_indices is None else frame_indices[i]
        tick = (
            int(1_000_000_000 + i * 469_000)
            if tick_sequence is None
            else int(tick_sequence[i])
        )
        segment = 0 if segments is None else segments[i]
        host = 40_000_000_000 + i * 11_730_000
        rows.append({
            "phase": "formal_global",
            "capture_index": i,
            "frame_index": idx,
            "camera_timestamp_ticks": tick,
            "camera_timestamp_frequency": 40_000_000.0,
            "camera_timestamp_s": tick / 40_000_000.0,
            "exposure_time_actual_s": 0.0003973,
            "frame_interval_s": 0.011725,
            "frame_valid": True,
            "dropped_frame_flag": False,
            "segment": segment,
            "width": 1024,
            "height": 1024,
            "image_ndim": 2,
            "dtype": "uint16",
            "driver_perf_counter_ns": host - 1_000_000,
            "host_read_start_perf_counter_ns": host - 500_000,
            "host_perf_counter_ns": host,
            "host_process_done_perf_counter_ns": host + 100_000,
            "read_duration_ns": 500_000,
            "process_duration_ns": 100_000,
            "pixel_min": None,
            "pixel_max": None,
            "pixel_mean": None,
            "pixel_p99": None,
            "count_ge_500": None,
            "count_ge_1000": None,
            "count_ge_55000": None,
        })
    return rows


class FakeGlobalCamera:
    def __init__(
        self,
        frames,
        *,
        width=8,
        height=8,
        segments=None,
        invalid=None,
        timeout_at=None,
        stream_events=None,
    ):
        self.frames = int(frames)
        self.width = int(width)
        self.height = int(height)
        self.segments = segments or [0] * self.frames
        self.invalid = set(invalid or ())
        self.timeout_at = timeout_at
        self.i = 0
        self.last_timing = None
        self.stream_events = list(stream_events or [])
        self.verification_mode = None
        self.started = False
        self.stop_calls = 0
        self.close_calls = 0
        self.image = np.zeros((height, width), dtype=np.uint16)

    def set_verification_mode(self, enabled=True):
        self.verification_mode = bool(enabled)

    def start_acquisition(self):
        self.started = True

    def read_newest_image(self):
        if self.timeout_at is not None and self.i == self.timeout_at:
            self.stream_events.append({
                "event": "stream_timeout",
                "frame_index": self.i,
                "last_frame_index": self.i - 1,
                "timeout_s": 0.8,
                "fail_fast": True,
            })
            raise AndorStreamTimeout(
                "simulated stream timeout",
                frame_index=self.i,
                last_frame_index=self.i - 1,
                timeout_s=0.8,
            )
        i = self.i
        if i >= self.frames:
            raise RuntimeError("fake camera exhausted")
        self.i += 1
        tick = 1_000_000_000 + i * 469_000
        segment = self.segments[i]
        self.last_timing = {
            "frame_index": i,
            "camera_timestamp_ticks": int(tick),
            "camera_timestamp_frequency": 40_000_000.0,
            "camera_timestamp_s": tick / 40_000_000.0,
            "host_perf_counter_ns": time.perf_counter_ns(),
            "exposure_time_actual_s": 0.0003973,
            "frame_interval_s": 0.011725,
            "frame_valid": i not in self.invalid,
            "dropped_frame_flag": False,
            "segment": int(segment),
        }
        return self.image

    def stop_acquisition(self):
        self.stop_calls += 1

    def close(self):
        self.close_calls += 1


CONFIG = {
    "mode": "Global",
    "shutter_readback": "Global",
    "period_readback_s": 0.01173,
    "exposure_requested_s": 0.0004,
    "roi": {"width": 8, "height": 8, "x0": 0, "y0": 0},
    "roi_validation": {"valid": True},
    "camera_info": {"width": 2560, "height": 2160},
}


def run_fake_main(camera, out, *, frames, width=8, height=8, extra_patches=()):
    stack = contextlib.ExitStack()
    with stack:
        stack.enter_context(
            mock.patch.object(g, "configure_camera", return_value=CONFIG)
        )
        stack.enter_context(
            mock.patch.object(andor_module, "AndorCamera", return_value=camera)
        )
        for patch in extra_patches:
            stack.enter_context(patch)
        return g.main([
            "--out", str(out), "--execute",
            "--frames", str(frames),
            "--width", str(width), "--height", str(height),
            "--offset-x", "2", "--offset-y", "82",
            "--roi-role", "formal_optical_path",
        ])


class GlobalValidationTests(unittest.TestCase):
    def test_lightweight_row_leaves_pixel_stats_empty(self):
        image = np.zeros((8, 8), dtype=np.uint16)
        camera = SimpleNamespace(
            last_timing={
                "frame_index": 3,
                "camera_timestamp_ticks": 123456789,
                "camera_timestamp_frequency": 40_000_000.0,
                "camera_timestamp_s": 3.086419725,
                "host_perf_counter_ns": 1000,
                "exposure_time_actual_s": 0.0003973,
                "frame_interval_s": 0.011725,
                "frame_valid": True,
                "dropped_frame_flag": False,
                "segment": 0,
            }
        )
        row = g.make_global_frame_row(
            camera,
            image,
            capture_index=4,
            read_start_perf_counter_ns=900,
            read_done_perf_counter_ns=1000,
        )
        self.assertEqual(row["frame_index"], 3)
        self.assertEqual(row["width"], 8)
        self.assertEqual(row["height"], 8)
        self.assertEqual(row["dtype"], "uint16")
        self.assertEqual(row["driver_perf_counter_ns"], 1000)
        self.assertEqual(row["host_perf_counter_ns"], 1000)
        self.assertGreaterEqual(row["process_duration_ns"], 0)
        for key in (
            "pixel_min", "pixel_max", "pixel_mean", "pixel_p99",
            "count_ge_500", "count_ge_1000", "count_ge_55000",
        ):
            self.assertIsNone(row[key])

        phase = common.phase_summary([row])["formal_global"]
        self.assertEqual(phase["frames"], 1)
        self.assertIsNone(phase["mean_avg"])
        self.assertIsNone(phase["pixel_max"])
        self.assertEqual(phase["host_first_ns"], 1000)

    def test_offline_replay_detects_204_432_and_backlog_segments(self):
        with (DATA_DIR / "global_roi_20261224_1548_frames.csv").open(
            encoding="utf-8-sig", newline=""
        ) as handle:
            rows = list(csv.DictReader(handle))
        result = g.validate_capture(
            rows,
            requested_frames=500,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.01173,
            stream_events=[],
        )
        timing = result["timing"]
        self.assertEqual(
            [e["frame_index"] for e in timing["interval_failures"]], [204, 432]
        )
        self.assertEqual(timing["valid_interval_count"], 497)
        self.assertEqual(timing["frames_with_intervals"], 499)
        self.assertEqual(timing["segment_change_count"], 2)
        self.assertEqual(
            [e["frame_index"] for e in timing["segment_changes"]], [204, 432]
        )
        self.assertIn("timestamp_interval_failures", result["validation_failures"])
        self.assertIn("segment_changes", result["validation_failures"])
        self.assertFalse(result["validation_passed"])

        diag = g.host_diagnostics(rows, timing)
        self.assertEqual(diag["host_timestamp_field"], "host_monotonic_ns")
        self.assertEqual(diag["segment_count"], 3)
        self.assertEqual(
            [(s["start_frame_index"], s["end_frame_index"]) for s in diag["segments"]],
            [(0, 203), (204, 431), (432, 499)],
        )
        lags = [s["relative_lag_ms"] for s in diag["segments"]]
        for actual, expected in zip(lags, (1931.86, 2103.46, 652.44)):
            self.assertAlmostEqual(actual, expected, delta=0.05)
        self.assertEqual(len(diag["segments"][0]["quarter_relative_lag_ms"]), 4)

    def test_continuous_capture_has_n_minus_one_valid_intervals(self):
        rows = make_rows(10)
        result = g.validate_capture(
            rows,
            requested_frames=10,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
            stream_events=[],
        )
        self.assertTrue(result["validation_passed"], result["validation_failures"])
        timing = result["timing"]
        self.assertEqual(timing["frames_with_intervals"], 9)
        self.assertEqual(timing["valid_interval_count"], 9)
        self.assertEqual(timing["interval_failure_count"], 0)
        self.assertEqual(timing["frame_index_failure_count"], 0)
        self.assertEqual(timing["segment_change_count"], 0)
        self.assertEqual(result["stream_event_count"], 0)

    def test_ten_thousand_frame_synthetic_timing_sequence_passes(self):
        rows = make_rows(10000)
        result = g.validate_capture(
            rows,
            requested_frames=10000,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
            stream_events=[],
        )
        self.assertTrue(result["validation_passed"], result["validation_failures"])
        self.assertEqual(result["timing"]["frames_with_intervals"], 9999)
        self.assertEqual(result["timing"]["valid_interval_count"], 9999)
        diagnostics = g.host_diagnostics(rows, result["timing"])
        self.assertEqual(diagnostics["segment_count"], 1)
        self.assertEqual(
            len(diagnostics["segments"][0]["quarter_relative_lag_ms"]), 4
        )

    def test_duplicate_or_invalid_timestamps_are_detected(self):
        rows = make_rows(5)
        rows[3]["camera_timestamp_ticks"] = rows[2]["camera_timestamp_ticks"]
        duplicate = g.validate_capture(
            rows,
            requested_frames=5,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
        )
        self.assertIn(
            "timestamp_interval_failures", duplicate["validation_failures"]
        )
        self.assertTrue(
            any(
                e["frame_index"] == 3
                and e["reason"] == "non_positive_or_missing_interval"
                for e in duplicate["timing"]["interval_failures"]
            )
        )

        invalid_rows = make_rows(5)
        invalid_rows[2]["frame_valid"] = False
        invalid = g.validate_capture(
            invalid_rows,
            requested_frames=5,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
        )
        self.assertEqual(invalid["timing"]["invalid_timestamp_frames"], 1)
        self.assertIn("invalid_timestamp_frames", invalid["validation_failures"])

    def test_missing_frames_and_nonzero_start_are_detected(self):
        rows = make_rows(5)
        del rows[2]
        missing = g.validate_capture(
            rows,
            requested_frames=5,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
        )
        self.assertIn("frame_count_mismatch", missing["validation_failures"])
        self.assertIn("frame_index_sequence", missing["validation_failures"])
        self.assertGreater(missing["timing"]["frame_index_failure_count"], 0)

        shifted = make_rows(5, frame_indices=[5, 6, 7, 8, 9])
        start = g.validate_capture(
            shifted,
            requested_frames=5,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
        )
        self.assertIn("frame_index_sequence", start["validation_failures"])

    def test_restart_with_normal_flags_or_events_fails(self):
        rows = make_rows(6, segments=[0, 0, 1, 1, 1, 1])
        restarted = g.validate_capture(
            rows,
            requested_frames=6,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
        )
        self.assertEqual(restarted["timing"]["segment_change_count"], 1)
        self.assertEqual(restarted["timing"]["interval_failure_count"], 0)
        self.assertIn("segment_changes", restarted["validation_failures"])

        clean = make_rows(6)
        evented = g.validate_capture(
            clean,
            requested_frames=6,
            requested_width=1024,
            requested_height=1024,
            requested_period_s=0.011725,
            stream_events=[{"event": "auto_restart", "frame_index": 2}],
        )
        self.assertIn("stream_events", evented["validation_failures"])
        self.assertFalse(evented["validation_passed"])

    def test_camera_fail_fast_timeout_records_event_and_keeps_preview_recovery(self):
        camera = object.__new__(AndorCamera)
        camera.is_grabbing = True
        camera._trigger_mode = "continuous"
        camera._received = 7
        camera.last_timing = {"frame_index": 6}
        camera._buffer_size = 16
        camera._read_timeout = lambda: 0.01
        camera._decode = lambda pointer, size: np.zeros((2, 2), dtype=np.uint16)
        camera._requeue = lambda pointer, size: None
        camera.ensure_calls = 0

        def ensure_continuous():
            camera.ensure_calls += 1
            return True

        camera.ensure_continuous = ensure_continuous
        camera.set_verification_mode(True)
        camera._wait_buffer = mock.Mock(side_effect=TimeoutError("simulated"))
        with self.assertRaises(AndorStreamTimeout) as ctx:
            camera.read_newest_image()
        self.assertEqual(ctx.exception.frame_index, 7)
        self.assertEqual(ctx.exception.last_frame_index, 6)
        self.assertEqual(camera.ensure_calls, 0)
        self.assertEqual(camera.stream_events[-1]["event"], "stream_timeout")
        self.assertTrue(camera.stream_events[-1]["fail_fast"])

        preview = object.__new__(AndorCamera)
        preview.is_grabbing = True
        preview._trigger_mode = "continuous"
        preview._received = 7
        preview.last_timing = {"frame_index": 6}
        preview._buffer_size = 16
        preview._read_timeout = lambda: 0.01
        preview._decode = lambda pointer, size: np.zeros((2, 2), dtype=np.uint16)
        preview._requeue = lambda pointer, size: None
        preview_calls = []
        preview.ensure_continuous = lambda: (preview_calls.append(1), True)[1]
        preview.set_verification_mode(False)
        preview._wait_buffer = mock.Mock(
            side_effect=[TimeoutError("simulated"), (object(), 16)]
        )
        with contextlib.redirect_stdout(io.StringIO()):
            image = preview.read_newest_image()
        self.assertEqual(image.shape, (2, 2))
        self.assertEqual(preview_calls, [1])
        self.assertEqual(
            [e["event"] for e in preview.stream_events],
            ["stream_timeout", "auto_restart"],
        )

    def test_main_lightweight_loop_writes_only_after_capture(self):
        camera = FakeGlobalCamera(6)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            frames_written_at = []
            summary_written_at = []
            original_write_frames = g.write_frames_csv
            original_write_json = g.write_json

            def write_frames(*args, **kwargs):
                frames_written_at.append(camera.i)
                return original_write_frames(*args, **kwargs)

            def write_summary(*args, **kwargs):
                summary_written_at.append(camera.i)
                return original_write_json(*args, **kwargs)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = run_fake_main(
                    camera,
                    out,
                    frames=6,
                    extra_patches=(
                        mock.patch.object(g, "write_frames_csv", side_effect=write_frames),
                        mock.patch.object(g, "write_json", side_effect=write_summary),
                        mock.patch.object(
                            g.time, "sleep",
                            side_effect=AssertionError("capture path must not sleep"),
                        ),
                        mock.patch(
                            "numpy.percentile",
                            side_effect=AssertionError(
                                "Global validation must not compute full-image stats"
                            ),
                        ),
                    ),
                )
            self.assertEqual(rc, 0, stdout.getvalue())
            self.assertEqual(stdout.getvalue().strip(), "OK")
            self.assertEqual(frames_written_at, [6])
            self.assertEqual(summary_written_at, [6])
            self.assertTrue(camera.started)
            self.assertEqual(camera.verification_mode, True)
            self.assertGreaterEqual(camera.stop_calls, 1)
            self.assertEqual(camera.close_calls, 1)
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["validation_passed"])
            self.assertEqual(summary["validation_failures"], [])
            self.assertEqual(summary["frame_checks"]["frames"], 6)
            self.assertEqual(summary["frame_checks"]["shape_mismatch_frames"], 0)
            self.assertEqual(summary["host_diagnostics"]["process_duration_ms"]["n"], 6)
            self.assertEqual(summary["host_diagnostics"]["segment_count"], 1)
            self.assertIsNone(summary["phases"]["formal_global"]["mean_avg"])
            self.assertIsNone(summary["phases"]["formal_global"]["pixel_p99_avg"])
            self.assertIsNone(summary["phases"]["formal_global"]["count_ge_500_avg"])
            with (out / "frames.csv").open(encoding="utf-8", newline="") as handle:
                csv_rows = list(csv.DictReader(handle))
            self.assertEqual(len(csv_rows), 6)
            for column in (
                "pixel_min", "pixel_max", "pixel_mean", "pixel_p99",
                "count_ge_500", "count_ge_1000", "count_ge_55000",
            ):
                self.assertTrue(all(row[column] == "" for row in csv_rows))
            self.assertTrue(all(row["driver_perf_counter_ns"] for row in csv_rows))
            self.assertTrue(all(row["host_perf_counter_ns"] for row in csv_rows))
            self.assertTrue(all(row["process_duration_ns"] for row in csv_rows))

    def test_validation_failure_never_prints_ok(self):
        camera = FakeGlobalCamera(5, segments=[0, 0, 1, 1, 1])
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = run_fake_main(camera, Path(tmp) / "out", frames=5)
            self.assertEqual(rc, 2)
            self.assertNotEqual(stdout.getvalue().strip(), "OK")
            self.assertIn("FAILED:", stdout.getvalue())
            summary = json.loads(
                (Path(tmp) / "out" / "summary.json").read_text(encoding="utf-8")
            )
            self.assertFalse(summary["ok"])
            self.assertFalse(summary["validation_passed"])
            self.assertIn("segment_changes", summary["validation_failures"])

    def test_fail_fast_timeout_marks_capture_failed_and_records_frame(self):
        camera = FakeGlobalCamera(5, timeout_at=2)
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = run_fake_main(camera, Path(tmp) / "out", frames=5)
            self.assertEqual(rc, 2)
            self.assertIn("FAILED:", stdout.getvalue())
            self.assertIn("stream_timeout@2", stdout.getvalue())
            summary = json.loads(
                (Path(tmp) / "out" / "summary.json").read_text(encoding="utf-8")
            )
            self.assertFalse(summary["ok"])
            self.assertIn("AndorStreamTimeout", summary["error"])
            self.assertIn("capture_exception", summary["validation_failures"])
            self.assertIn("stream_events", summary["validation_failures"])
            self.assertEqual(summary["stream_events"][-1]["event"], "stream_timeout")
            self.assertEqual(summary["stream_events"][-1]["frame_index"], 2)
            with (Path(tmp) / "out" / "frames.csv").open(
                encoding="utf-8", newline=""
            ) as handle:
                self.assertEqual(
                    [row["frame_index"] for row in csv.DictReader(handle)],
                    ["0", "1"],
                )

    def test_output_write_failures_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out_frames_fail"
            camera = FakeGlobalCamera(4)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), mock.patch.object(
                g, "write_frames_csv", side_effect=OSError("disk full")
            ):
                rc = run_fake_main(camera, out, frames=4)
            self.assertEqual(rc, 2)
            self.assertIn("FAILED:", stdout.getvalue())
            self.assertIn("disk full", stdout.getvalue())
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertFalse(summary["ok"])
            self.assertTrue(summary["validation_passed"])
            self.assertTrue(any("frames csv" in e for e in summary["errors"]))
            self.assertTrue(any("disk full" in e for e in summary["output_errors"]))

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out_summary_fail"
            camera = FakeGlobalCamera(4)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), mock.patch.object(
                g, "write_json", side_effect=OSError("read-only")
            ):
                rc = run_fake_main(camera, out, frames=4)
            self.assertEqual(rc, 2)
            self.assertIn("FAILED:", stdout.getvalue())
            self.assertIn("read-only", stdout.getvalue())
            self.assertFalse((out / "summary.json").exists())
            self.assertTrue((out / "frames.csv").exists())


if __name__ == "__main__":
    unittest.main()
