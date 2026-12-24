import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

APP_DIR = Path(__file__).resolve().parents[1] / "app"
TOOLS_DIR = APP_DIR / "tools"
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from laser_camera_field_common import configure_camera, frame_row  # noqa: E402
from global_formal_param_check import timing_validation  # noqa: E402
import darkfield_recovery_test  # noqa: E402
import global_formal_param_check  # noqa: E402
import laser_camera_field_common as field_common  # noqa: E402
import post_off_frame_stats  # noqa: E402


class FastDeadline:
    def __init__(self, max_total_s):
        self.limit = float(max_total_s)

    def check(self, stage):
        return None

    def sleep(self, seconds, stage):
        return None

    def elapsed_s(self):
        return 0.0

    def remaining_s(self):
        return self.limit


class RecordingDeadline(FastDeadline):
    instances = []

    def __init__(self, max_total_s):
        super().__init__(max_total_s)
        self.sleeps = []
        RecordingDeadline.instances.append(self)

    def sleep(self, seconds, stage):
        self.sleeps.append(float(seconds))


class StageTimeoutDeadline(FastDeadline):
    def __init__(self, max_total_s):
        super().__init__(max_total_s)
        self._raised = False

    def check(self, stage):
        if not self._raised and "before power step" in str(stage):
            self._raised = True
            raise field_common.DeadlineExceeded(f"simulated timeout at {stage}")

    def elapsed_s(self):
        return self.limit + 1.0 if self._raised else 0.0


class FakeLaser:
    def __init__(
        self,
        *,
        zero_ok=True,
        zero_raises_after_on=False,
        off_plan=None,
        on_ok=True,
        bad_steps=(),
        fresh_zero_ok=True,
        invalid_power_percent_after_on=(),
    ):
        self.zero_ok = zero_ok
        self.zero_raises_after_on = zero_raises_after_on
        self.off_plan = list(off_plan) if off_plan is not None else []
        self.on_ok = on_ok
        self.bad_steps = set(bad_steps)
        self.fresh_zero_ok = fresh_zero_ok
        self.invalid_power_percent_after_on = set(
            int(v) for v in invalid_power_percent_after_on
        )
        self.calls = []
        self.on_calls = 0
        self.off_calls = 0
        self.power = None
        self.power_requested = None
        self.power_query_valid = False
        self.power_read_at_monotonic = None
        self.power_read_at_wall = None
        self.last_power_transaction = None
        self.last_transaction = None
        self._read_clock = 0.0

    def connect(self, port):
        self.calls.append(("connect", port))

    def close(self):
        self.calls.append(("close",))

    def set_power(self, percent):
        percent = int(round(percent))
        self.calls.append(("set_power", percent))
        if percent == 0 and self.zero_raises_after_on and self.on_calls > 0:
            self.last_power_transaction = {"requested": 0, "simulated_error": True}
            raise TimeoutError("simulated zero timeout")
        self.power_requested = percent
        readback_valid = True
        if percent == 0 and not self.zero_ok:
            readback_valid = False
        if 0 < percent in self.bad_steps:
            readback_valid = False
        if percent == 0 and self.on_calls > 0 and not self.fresh_zero_ok:
            readback_valid = False
        if readback_valid:
            self.power = percent
            self.power_query_valid = True
            self._read_clock += 1.0
            self.power_read_at_monotonic = self._read_clock
            self.power_read_at_wall = self._read_clock
        else:
            self.power_query_valid = False
        invalid_power_frames = []
        if self.on_calls > 0 and percent in self.invalid_power_percent_after_on:
            # Keep the public/readback fields "valid" here deliberately: the
            # shared confirmation helper itself must reject the corrupted batch.
            invalid_power_frames = ["aa 55 01 08 01 50 00 0d"]
        self.last_power_transaction = {
            "requested": percent,
            "command_sent": True,
            "readback_valid": readback_valid,
            "readback": percent if readback_valid else None,
            "readback_matches_request": bool(readback_valid),
            "power": self.power,
            "power_requested": self.power_requested,
            "power_query_valid": self.power_query_valid,
            "invalid_power_frame_count": len(invalid_power_frames),
            "power_batch_invalid": bool(invalid_power_frames),
            "response_parse": {
                "power_values": [percent] if readback_valid else [],
                "invalid_power_frames": invalid_power_frames,
                "power_conflict": False,
            },
        }
        return percent

    def laser_on(self, verify=True):
        self.calls.append(("laser_on",))
        self.on_calls += 1
        self.last_transaction = {"action": "laser_on"}
        return self.on_ok

    def laser_off(self, verify=True):
        self.calls.append(("laser_off",))
        self.off_calls += 1
        self.last_transaction = {"action": "laser_off"}
        if self.off_plan:
            outcome = self.off_plan.pop(0)
            if outcome == "raise":
                raise TimeoutError("simulated laser_off timeout")
            return bool(outcome)
        return True


class FakeClock:
    """Monotonic clock used only to test time-budget preflight logic."""

    def __init__(self, t=0.0):
        self.t = float(t)

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += float(seconds)


class ClockAdvancingLaser(FakeLaser):
    """FakeLaser that jumps the shared clock when laser_on completes."""

    def __init__(self, clock, advance_to, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.advance_to = float(advance_to)
        self.off_clock_times = []

    def laser_on(self, verify=True):
        result = super().laser_on(verify=verify)
        self.clock.t = self.advance_to
        return result

    def laser_off(self, verify=True):
        self.off_clock_times.append(self.clock.t)
        return super().laser_off(verify=verify)


class FakeCamera:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.start_called = False
        self.stop_called = False
        self.closed = False

    def start_acquisition(self):
        self.start_called = True

    def stop_acquisition(self):
        self.stop_called = True

    def close(self):
        self.closed = True


class FakeCapture:
    def __init__(self, error_phases=(), stop_raises=False):
        self.error_phases = set(error_phases)
        self.stop_raises = stop_raises
        self.rows = []
        self.errors = []
        self.phases = []
        self.stop_called = False

    def start(self):
        return None

    def _row(self, phase, mean, maximum):
        return {
            "host_monotonic_ns": field_common.monotonic_ns(),
            "phase": phase,
            "pixel_mean": float(mean),
            "pixel_max": int(maximum),
            "count_ge_500": 1 if maximum >= 500 else 0,
            "count_ge_1000": 1 if maximum >= 1000 else 0,
            "frame_index": len(self.rows),
            "camera_timestamp_ticks": len(self.rows),
            "camera_timestamp_s": 0.0,
        }

    def set_phase(self, phase):
        self.phases.append(phase)
        if phase == "baseline_off":
            self.rows.append(self._row(phase, 100.0, 120))
        elif phase == "laser_on_pre_off":
            self.rows.append(self._row(phase, 300.0, 1000))
        elif phase == "post_off_window":
            self.rows.append(self._row(phase, 110.0, 200))
        if phase in self.error_phases:
            self.errors.append(f"simulated capture error at {phase}")

    def snapshot(self):
        return list(self.rows)

    def stop(self):
        self.stop_called = True
        if self.stop_raises:
            raise RuntimeError("simulated camera thread stop error")


class FakeRoiCamera:
    def __init__(self, x0, y0, full_w=2560, full_h=2160):
        self.actual_x0 = x0
        self.actual_y0 = y0
        self.full_w = full_w
        self.full_h = full_h
        self.shutter = "Global"
        self.exposure = 0.0004
        self.period = 0.01173

    def shutter_modes(self):
        return ["Global", "Rolling"]

    def set_shutter_mode(self, mode):
        self.shutter = mode
        return mode

    def shutter_mode(self):
        return self.shutter

    def info(self):
        return {"width": self.full_w, "height": self.full_h}

    def set_roi(self, width, height, off_x, off_y):
        return {
            "width": int(width),
            "height": int(height),
            "x0": self.actual_x0,
            "y0": self.actual_y0,
        }

    def set_ex_time(self, seconds):
        self.exposure = float(seconds)

    def set_frame_period(self, seconds):
        self.period = float(seconds)

    def set_trigger_mode(self, mode):
        return None

    def set_metadata_enabled(self, enabled):
        return None

    def metadata_info(self):
        return {
            "metadata_enabled_readback": True,
            "metadata_timestamp_readback": True,
            "exposure_time_readback_s": self.exposure,
        }

    def reset_timing_session(self):
        return None

    def get_frame_period(self):
        return self.period


class FakeDarkfieldCapture:
    """Patch target for darkfield capture_for tests."""

    def __init__(self, bright_means, dark_mean=100.0, ticker=None):
        self.bright_means = list(bright_means)
        self.dark_mean = float(dark_mean)
        self.ticker = ticker if ticker is not None else field_common.monotonic_ns

    def __call__(self, camera, seconds, phase, rows, deadline=None, on_guard=None,
                 cleanup_reserve_s=None):
        if "bright" in phase:
            cycle = int(str(phase).split("_")[1])
            mean = self.bright_means[cycle - 1]
        else:
            mean = self.dark_mean
        rows.append({
            "host_monotonic_ns": self.ticker(),
            "phase": phase,
            "pixel_mean": float(mean),
            "pixel_max": int(max(1000, mean * 2)),
            "count_ge_500": 1 if mean >= 500 else 0,
            "count_ge_1000": 1 if mean >= 500 else 0,
            "frame_index": len(rows),
            "camera_timestamp_ticks": len(rows),
            "camera_timestamp_s": 0.0,
        })
        return 1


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


class FieldScriptSafetyTests(unittest.TestCase):
    def _run_post(self, out, *, laser, capture, deadline_cls=FastDeadline, extra=None):
        args = [
            "--out", str(out),
            "--execute", "--allow-laser-on",
            "--power", "80",
            "--baseline-s", "0", "--pre-on-s", "0", "--post-off-s", "0",
            "--max-total-s", "600", "--max-on-s", "600",
        ]
        if extra:
            args.extend(extra)
        with mock.patch.object(post_off_frame_stats, "Deadline", deadline_cls), \
             mock.patch.object(post_off_frame_stats, "configure_camera",
                               lambda *a, **k: {"roi": {"width": 1024, "height": 1024}}):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = post_off_frame_stats.main(
                    args,
                    camera_factory=lambda **kwargs: FakeCamera(),
                    laser_factory=lambda: laser,
                    capture_factory=lambda cam: capture,
                )
        summary = json.loads((Path(out) / "summary.json").read_text(encoding="utf-8"))
        return rc, summary

    def _run_dark(self, out, *, laser, capture_fn, deadline_cls=FastDeadline,
                  mode="power_zero", cycles=1, extra=None):
        args = [
            "--out", str(out),
            "--execute", "--allow-laser-on",
            "--power", "80", "--cycles", str(cycles), "--mode", mode,
            "--dark-s", "0", "--bright-s", "0", "--settle-s", "0",
            "--initial-dark-s", "0",
            "--max-total-s", "600", "--max-on-s", "600",
        ]
        if extra:
            args.extend(extra)
        with mock.patch.object(darkfield_recovery_test, "Deadline", deadline_cls), \
             mock.patch.object(darkfield_recovery_test, "configure_camera",
                               lambda *a, **k: {"roi": {"width": 1024, "height": 1024}}), \
             mock.patch.object(darkfield_recovery_test, "capture_for", capture_fn):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = darkfield_recovery_test.main(
                    args,
                    camera_factory=lambda **kwargs: FakeCamera(),
                    laser_factory=lambda: laser,
                )
        summary = json.loads((Path(out) / "summary.json").read_text(encoding="utf-8"))
        return rc, summary

    def test_initial_zero_missing_blocks_open_for_both_entries(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(zero_ok=False)
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]),
                    )
                self.assertNotEqual(rc, 0)
                self.assertNotIn(("laser_on",), laser.calls)
                self.assertFalse(summary["run_completed"])
                self.assertFalse(summary["ok"])
                self.assertFalse(summary["checks"]["safety"]["initial_off_zero"])

    def test_initial_off_failure_blocks_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser(off_plan=[False])
            rc, summary = self._run_dark(
                Path(tmp) / "out", laser=laser,
                capture_fn=FakeDarkfieldCapture([200.0]),
            )
            self.assertNotEqual(rc, 0)
            self.assertNotIn(("laser_on",), laser.calls)
            self.assertFalse(summary["checks"]["safety"]["initial_off_zero"])

    def test_shared_independent_off_survives_zero_and_log_errors(self):
        laser = FakeLaser(zero_raises_after_on=True)
        laser.laser_on()
        result = field_common.independent_off(laser, "test_cleanup")
        self.assertEqual(laser.off_calls, 1)
        self.assertFalse(result["zero_confirmed"])
        self.assertTrue(result["off_confirmed"])
        self.assertIn("simulated zero timeout", result["zero_error"])

        laser2 = FakeLaser()
        with mock.patch.object(field_common, "power_transaction_summary",
                               side_effect=RuntimeError("log serialize")), \
             mock.patch.object(field_common, "transaction_summary",
                               side_effect=RuntimeError("log serialize")):
            result2 = field_common.independent_off(laser2, "log_failure")
        self.assertEqual(laser2.off_calls, 1)
        self.assertIn("serialization_error", result2["power_transaction"])
        self.assertIn("serialization_error", result2["off_transaction"])

    def test_persistent_zero_exception_after_on_still_off_both_entries(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(zero_raises_after_on=True)
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]),
                    )
                self.assertNotEqual(rc, 0)
                self.assertGreaterEqual(laser.off_calls, 2)
                self.assertEqual(laser.on_calls, 1)
                self.assertFalse(summary["ok"])
                self.assertIn("simulated zero timeout", summary.get("error", ""))

    def test_cleanup_confirmation_failure_reflected_in_ok_and_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser(off_plan=[True, True, False])
            rc, summary = self._run_post(
                Path(tmp) / "post", laser=laser, capture=FakeCapture()
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(summary["ok"])
            self.assertFalse(summary["checks"]["safety"]["final_cleanup"])
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser(off_plan=[True, False])
            rc, summary = self._run_dark(
                Path(tmp) / "dark", laser=laser,
                capture_fn=FakeDarkfieldCapture([200.0]),
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(summary["ok"])
            self.assertFalse(summary["checks"]["safety"]["final_cleanup"])
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser(off_plan=[True, True, "raise"])
            rc, summary = self._run_post(
                Path(tmp) / "post", laser=laser, capture=FakeCapture()
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(summary["ok"])
            self.assertIn("simulated laser_off timeout", summary.get("final_cleanup_error", ""))
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser(off_plan=[True, "raise"])
            rc, summary = self._run_dark(
                Path(tmp) / "dark", laser=laser,
                capture_fn=FakeDarkfieldCapture([200.0]),
            )
            self.assertNotEqual(rc, 0)
            self.assertFalse(summary["ok"])
            self.assertIn("simulated laser_off timeout", summary.get("final_cleanup_error", ""))

    def test_normal_post_off_order_ramps_after_on_with_two_second_dwells(self):
        laser = FakeLaser()
        capture = FakeCapture()
        RecordingDeadline.instances.clear()
        with tempfile.TemporaryDirectory() as tmp:
            rc, summary = self._run_post(
                Path(tmp) / "out", laser=laser, capture=capture,
                deadline_cls=RecordingDeadline,
            )
        self.assertEqual(rc, 0, summary.get("error"))
        self.assertTrue(summary["actual_laser_on_duration_known"])
        self.assertIsNotNone(summary["actual_laser_on_duration_s"])
        calls = laser.calls
        on_index = calls.index(("laser_on",))
        before_on_nonzero = [
            c for c in calls[:on_index]
            if c[0] == "set_power" and c[1] != 0
        ]
        self.assertEqual(before_on_nonzero, [])
        self.assertEqual(calls[on_index + 1], ("set_power", 0))  # fresh post-on readback
        ramp = [
            c[1] for c in calls[on_index:]
            if c[0] == "set_power" and c[1] != 0
        ]
        self.assertEqual(ramp, [30, 50, 80])
        self.assertLess(capture.phases.index("baseline_off"), capture.phases.index("ramp_up"))
        self.assertLess(capture.phases.index("ramp_up"), capture.phases.index("laser_on_pre_off"))
        self.assertGreaterEqual(
            sum(1 for s in RecordingDeadline.instances[-1].sleeps if abs(s - 2.0) < 1e-9),
            4,
        )

    def test_normal_darkfield_up_down_order_with_two_second_dwells(self):
        laser = FakeLaser()
        RecordingDeadline.instances.clear()
        with tempfile.TemporaryDirectory() as tmp:
            rc, summary = self._run_dark(
                Path(tmp) / "out", laser=laser,
                capture_fn=FakeDarkfieldCapture([200.0, 200.0, 200.0]),
                cycles=3,
                deadline_cls=RecordingDeadline,
            )
        self.assertEqual(rc, 0, summary.get("error"))
        self.assertTrue(summary["actual_laser_on_duration_known"])
        self.assertIsNotNone(summary["actual_laser_on_duration_s"])
        calls = laser.calls
        on_index = calls.index(("laser_on",))
        self.assertEqual(
            [c for c in calls[:on_index] if c[0] == "set_power" and c[1] != 0],
            [],
        )
        self.assertEqual(calls[on_index + 1], ("set_power", 0))  # fresh post-on readback
        powers = [
            c[1] for c in calls[on_index:]
            if c[0] == "set_power" and c[1] != 0
        ]
        self.assertEqual(powers, [30, 50, 80, 50, 30] * 3)
        self.assertGreaterEqual(
            sum(1 for s in RecordingDeadline.instances[-1].sleeps if abs(s - 2.0) < 1e-9),
            19,
        )

    def test_ramp_dwell_below_two_seconds_rejected(self):
        for module in (post_off_frame_stats, darkfield_recovery_test):
            with self.subTest(module=module.__name__), \
                 tempfile.TemporaryDirectory() as tmp, \
                 contextlib.redirect_stderr(io.StringIO()):
                args = ["--out", str(Path(tmp) / "out"), "--power", "80",
                        "--ramp-dwell-s", "1.9"]
                with self.assertRaises(SystemExit):
                    module.main(args)

    def test_bad_ramp_readback_blocks_further_ramp_and_cleans_up(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(bad_steps={50})
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]),
                    )
                self.assertNotEqual(rc, 0)
                self.assertNotIn(("set_power", 80), laser.calls)
                self.assertGreaterEqual(laser.off_calls, 1)
                self.assertFalse(summary["ok"])

    def test_camera_thread_error_and_stop_error_do_not_skip_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser()
            capture = FakeCapture(error_phases={"laser_on_pre_off"})
            rc, summary = self._run_post(
                Path(tmp) / "out", laser=laser, capture=capture
            )
            self.assertNotEqual(rc, 0)
            self.assertGreaterEqual(laser.off_calls, 1)
            self.assertIn("camera capture error", summary.get("error", ""))
        with tempfile.TemporaryDirectory() as tmp:
            laser = FakeLaser()
            capture = FakeCapture(stop_raises=True)
            rc, summary = self._run_post(
                Path(tmp) / "out", laser=laser, capture=capture
            )
            self.assertNotEqual(rc, 0)
            self.assertGreaterEqual(laser.off_calls, 1)
            self.assertIn("camera thread stop error", summary.get("capture_stop_error", ""))
            self.assertFalse(summary["ok"])

    def test_timeout_stops_ramp_and_still_attempts_off(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser()
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture(),
                        deadline_cls=StageTimeoutDeadline,
                    )
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]),
                        deadline_cls=StageTimeoutDeadline,
                    )
                self.assertNotEqual(rc, 0)
                self.assertGreaterEqual(laser.off_calls, 1)
                self.assertIn("simulated timeout", summary.get("error", ""))
                self.assertFalse(summary["ok"])

    def test_no_bright_response_is_run_complete_but_experiment_invalid(self):
        laser = FakeLaser()
        with tempfile.TemporaryDirectory() as tmp:
            rc, summary = self._run_dark(
                Path(tmp) / "out", laser=laser,
                capture_fn=FakeDarkfieldCapture([100.0, 100.0]),
                cycles=2,
            )
        self.assertNotEqual(rc, 0)
        self.assertTrue(summary["run_completed"])
        self.assertFalse(summary["experiment_valid"])
        self.assertFalse(summary["ok"])
        self.assertFalse(summary["checks"]["experiment"]["bright_responses"])
        self.assertTrue(summary["checks"]["safety"]["initial_off_zero"])

    def test_bright_repeatability_failure_is_detected(self):
        laser = FakeLaser()
        with tempfile.TemporaryDirectory() as tmp:
            rc, summary = self._run_dark(
                Path(tmp) / "out", laser=laser,
                capture_fn=FakeDarkfieldCapture([200.0, 500.0]),
                cycles=2,
            )
        self.assertNotEqual(rc, 0)
        self.assertTrue(summary["run_completed"])
        self.assertTrue(summary["checks"]["experiment"]["bright_responses"])
        self.assertFalse(summary["checks"]["experiment"]["bright_repeatability"])
        self.assertFalse(summary["experiment_valid"])
        self.assertFalse(summary["ok"])

    def test_power_zero_and_full_off_restart_modes_are_distinct(self):
        results = {}
        for mode in ("power_zero", "full_off_restart"):
            with tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser()
                rc, summary = self._run_dark(
                    Path(tmp) / "out", laser=laser,
                    capture_fn=FakeDarkfieldCapture([200.0, 200.0]),
                    mode=mode, cycles=2,
                )
                results[mode] = (laser, summary)
        pz_laser, pz_summary = results["power_zero"]
        fo_laser, fo_summary = results["full_off_restart"]
        self.assertEqual(pz_laser.on_calls, 1)
        self.assertEqual(fo_laser.on_calls, 2)
        self.assertEqual(pz_laser.off_calls, 2)  # initial + final cleanup
        self.assertEqual(fo_laser.off_calls, 4)  # initial + 2 cycles + cleanup
        self.assertEqual(pz_summary["mode"], "power_zero")
        self.assertEqual(fo_summary["mode"], "full_off_restart")
        self.assertIn("cycle_1_dark_0pct", pz_summary["phases"])
        self.assertNotIn("cycle_1_dark_full_off", pz_summary["phases"])
        self.assertIn("cycle_1_dark_full_off", fo_summary["phases"])
        self.assertNotIn("cycle_1_dark_0pct", fo_summary["phases"])

    def test_planned_duration_budget_rejects_insufficient_limit(self):
        for module, extra in (
            (post_off_frame_stats, ["--power", "80"]),
            (darkfield_recovery_test, ["--power", "80"]),
        ):
            with self.subTest(module=module.__name__), \
                 tempfile.TemporaryDirectory() as tmp, \
                 contextlib.redirect_stderr(io.StringIO()):
                args = ["--out", str(Path(tmp) / "out"), "--max-total-s", "5"] + extra
                with self.assertRaises(SystemExit):
                    module.main(args)

    def test_post_on_stale_zero_cache_is_not_accepted(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(fresh_zero_ok=False)
                RecordingDeadline.instances.clear()
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture(),
                        deadline_cls=RecordingDeadline,
                    )
                    safety_key = "laser_on_at_0pct"
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0, 200.0, 200.0]),
                        cycles=3, deadline_cls=RecordingDeadline,
                    )
                    safety_key = "laser_on"
                self.assertNotEqual(rc, 0)
                self.assertEqual(laser.on_calls, 1)
                self.assertFalse(any(
                    c[0] == "set_power" and c[1] != 0 for c in laser.calls
                ))
                self.assertGreaterEqual(laser.off_calls, 2)
                self.assertFalse(summary["checks"]["safety"][safety_key])
                self.assertFalse(summary["ok"])
                self.assertFalse(any(
                    abs(s - 2.0) < 1e-9
                    for deadline in RecordingDeadline.instances
                    for s in deadline.sleeps
                ))

    def test_deadline_and_on_guard_reject_nonfinite_values(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                field_common.Deadline(bad)
            with self.assertRaises(ValueError):
                field_common.OnTimeGuard(bad)
        deadline = field_common.Deadline(10.0)
        with self.assertRaises(ValueError):
            deadline.sleep(float("nan"), "bad sleep")

    def test_on_time_guard_bounds_continuous_laser_on_episode(self):
        guard = field_common.OnTimeGuard(1.0)
        with mock.patch.object(
            field_common.time, "monotonic", side_effect=[0.0, 0.0, 2.0, 2.0]
        ):
            guard.start("episode")
            with self.assertRaises(field_common.OnTimeExceeded):
                guard.check("during episode")
            guard.stop()
        self.assertFalse(guard.active)
        self.assertGreater(guard.max_episode_s, 1.0)

    def test_nonfinite_duration_threshold_and_power_arguments_rejected(self):
        post_options = [
            "--baseline-s", "--pre-on-s", "--post-off-s", "--ramp-dwell-s",
            "--max-total-s", "--max-on-s", "--min-bright-contrast",
            "--exposure-ms", "--period-ms",
        ]
        dark_options = [
            "--initial-dark-s", "--dark-s", "--bright-s", "--settle-s",
            "--ramp-dwell-s", "--max-total-s", "--max-on-s",
            "--min-bright-contrast", "--max-bright-rel-range",
            "--max-dark-rel-range", "--max-dark-drift",
            "--max-dark-local-high-excess", "--max-dark-bright-spot-excess",
            "--max-bright-net-rel-range", "--exposure-ms", "--period-ms",
        ]
        for module, options in (
            (post_off_frame_stats, post_options),
            (darkfield_recovery_test, dark_options),
        ):
            for option in options:
                with self.subTest(module=module.__name__, option=option), \
                     tempfile.TemporaryDirectory() as tmp, \
                     contextlib.redirect_stderr(io.StringIO()):
                    args = [
                        "--out", str(Path(tmp) / "out"), "--power", "80",
                        option, "nan",
                    ]
                    with self.assertRaises(SystemExit):
                        module.main(args)
            with self.subTest(module=module.__name__, option="--power"), \
                 tempfile.TemporaryDirectory() as tmp, \
                 contextlib.redirect_stderr(io.StringIO()):
                args = ["--out", str(Path(tmp) / "out"), "--power", "nan"]
                with self.assertRaises(SystemExit):
                    module.main(args)

    def test_custom_ramp_ladder_must_keep_agreed_intermediates(self):
        for module, extra in (
            (post_off_frame_stats, ["--power", "80"]),
            (darkfield_recovery_test, ["--power", "80"]),
        ):
            for ladder in ("0,80", "0,20,40,80"):
                with self.subTest(module=module.__name__, ladder=ladder), \
                     tempfile.TemporaryDirectory() as tmp, \
                     contextlib.redirect_stderr(io.StringIO()):
                    args = [
                        "--out", str(Path(tmp) / "out"),
                        "--ramp-levels", ladder,
                    ] + extra
                    with self.assertRaises(SystemExit):
                        module.main(args)

    def test_execute_requires_explicit_max_on_separate_from_total(self):
        for module, extra in (
            (post_off_frame_stats, []),
            (darkfield_recovery_test, []),
        ):
            with self.subTest(module=module.__name__), \
                 tempfile.TemporaryDirectory() as tmp, \
                 contextlib.redirect_stderr(io.StringIO()):
                args = [
                    "--out", str(Path(tmp) / "out"), "--power", "80",
                    "--execute", "--allow-laser-on",
                ] + extra
                with self.assertRaises(SystemExit):
                    module.main(args)
            with self.subTest(module=module.__name__, mode="dry-run-too-low"), \
                 tempfile.TemporaryDirectory() as tmp, \
                 contextlib.redirect_stderr(io.StringIO()):
                args = [
                    "--out", str(Path(tmp) / "out"), "--power", "80",
                    "--max-on-s", "1.0",
                ] + extra
                with self.assertRaises(SystemExit):
                    module.main(args)

    def test_darkfield_baseline_drift_local_high_and_minimum_cycles(self):
        args = types.SimpleNamespace(**darkfield_recovery_test.DEFAULTS)
        args.power = 80
        args.mode = "power_zero"
        cycle_meta = [
            {"cycle": i, "bright_phase": "b", "dark_phase": "d"}
            for i in range(1, 4)
        ]
        phases = {
            "initial_dark_0pct": {"mean_avg": 102.5},
            "b": {"mean_avg": 300.0},
            "d": {"mean_avg": 180.0},
        }
        one = darkfield_recovery_test.evaluate_cycles(cycle_meta[:1], phases, args)
        three = darkfield_recovery_test.evaluate_cycles(cycle_meta, phases, args)
        self.assertFalse(one["cycle_count_ok"])
        self.assertFalse(one["bright_repeatability_ok"])
        self.assertFalse(one["dark_repeatability_ok"])
        self.assertFalse(one["bright_net_repeatability_ok"])
        self.assertTrue(three["cycle_count_ok"])
        self.assertTrue(three["all_bright_responses_ok"])
        self.assertFalse(three["dark_baseline_drift_ok"])
        self.assertFalse(three["all_metrics_ok"])

        good_phases = {
            "initial_dark_0pct": {
                "mean_avg": 100.0, "pixel_p99_max": 110.0,
                "count_ge_1000_max": 0,
            },
            "b": {
                "mean_avg": 300.0, "pixel_p99_max": 500.0,
                "count_ge_1000_max": 1,
            },
            "d": {
                "mean_avg": 100.0, "pixel_p99_max": 115.0,
                "count_ge_1000_max": 0,
            },
        }
        good = darkfield_recovery_test.evaluate_cycles(cycle_meta, good_phases, args)
        self.assertTrue(good["cycle_count_ok"])
        self.assertTrue(good["dark_baseline_drift_ok"])
        self.assertTrue(good["dark_local_high_ok"])
        self.assertTrue(good["dark_abnormal_bright_spots_ok"])
        self.assertTrue(good["bright_net_repeatability_ok"])
        self.assertTrue(good["all_metrics_ok"])

    def test_darkfield_local_high_and_abnormal_bright_spot_detection(self):
        args = types.SimpleNamespace(**darkfield_recovery_test.DEFAULTS)
        args.power = 80
        args.mode = "power_zero"
        cycle_meta = [
            {"cycle": i, "bright_phase": "b", "dark_phase": "d"}
            for i in range(1, 4)
        ]
        phases = {
            "initial_dark_0pct": {
                "mean_avg": 100.0, "pixel_p99_max": 110.0,
                "count_ge_1000_max": 0,
            },
            "b": {
                "mean_avg": 300.0, "pixel_p99_max": 500.0,
                "count_ge_1000_max": 1,
            },
            "d": {
                "mean_avg": 100.0, "pixel_p99_max": 190.0,
                "count_ge_1000_max": 2,
            },
        }
        metrics = darkfield_recovery_test.evaluate_cycles(cycle_meta, phases, args)
        self.assertTrue(metrics["dark_baseline_drift_ok"])
        self.assertFalse(metrics["dark_local_high_ok"])
        self.assertFalse(metrics["dark_abnormal_bright_spots_ok"])
        self.assertFalse(metrics["all_metrics_ok"])

    def test_bright_net_repeatability_detects_residual_signal_drift(self):
        args = types.SimpleNamespace(**darkfield_recovery_test.DEFAULTS)
        args.power = 80
        args.mode = "power_zero"
        cycle_meta = [
            {"cycle": i, "bright_phase": f"b{i}", "dark_phase": f"d{i}"}
            for i in range(1, 4)
        ]
        phases = {
            "initial_dark_0pct": {
                "mean_avg": 100.0, "pixel_p99_max": 110.0,
                "count_ge_1000_max": 0,
            },
            "b1": {"mean_avg": 300.0, "pixel_p99_max": 500.0, "count_ge_1000_max": 1},
            "b2": {"mean_avg": 360.0, "pixel_p99_max": 500.0, "count_ge_1000_max": 1},
            "b3": {"mean_avg": 300.0, "pixel_p99_max": 500.0, "count_ge_1000_max": 1},
            "d1": {"mean_avg": 100.0, "pixel_p99_max": 115.0, "count_ge_1000_max": 0},
            "d2": {"mean_avg": 100.0, "pixel_p99_max": 115.0, "count_ge_1000_max": 0},
            "d3": {"mean_avg": 100.0, "pixel_p99_max": 115.0, "count_ge_1000_max": 0},
        }
        metrics = darkfield_recovery_test.evaluate_cycles(cycle_meta, phases, args)
        self.assertTrue(metrics["bright_repeatability_ok"])
        self.assertTrue(metrics["dark_repeatability_ok"])
        self.assertFalse(metrics["bright_net_repeatability_ok"])
        self.assertFalse(metrics["all_metrics_ok"])

    def test_real_controller_requires_fresh_post_on_zero_readback(self):
        from laser_controller import (
            CMD_POWER,
            LASER_OFF_FRAME,
            LASER_ON_FRAME,
            STATUS_QUERY_FRAME,
            LaserController,
        )

        def make_controller(power_responses):
            controller = LaserController()
            controller.action_settle_s = 0.0
            controller.status_interval_s = 0.0
            controller.status_wait_s = 0.0
            controller.action_retry_interval_s = 0.0
            state = {"value": 0xB0}
            power_index = {"value": 0}

            def power_frame(value):
                body = bytes([1, CMD_POWER, 1, value])
                return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])

            def state_frame(value):
                body = bytes([1, 0x02, 1, value])
                return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])

            def send(frame, wait_s=0):
                if frame == LASER_ON_FRAME:
                    state["value"] = 0x0B
                if frame == LASER_OFF_FRAME:
                    state["value"] = 0xB0
                if len(frame) > 3 and frame[3] == CMD_POWER:
                    index = power_index["value"]
                    power_index["value"] += 1
                    response = power_responses[index] if index < len(power_responses) else 0
                    frames = [] if response is None else [power_frame(response)]
                elif frame == STATUS_QUERY_FRAME:
                    frames = [state_frame(state["value"])]
                else:
                    frames = []
                controller._update_state(frames)
                return frames

            controller._send = send
            return controller

        controller = make_controller([0, 0])
        initial = field_common.independent_off(controller, "initial")
        self.assertTrue(initial["both_confirmed"])
        before_stamp = controller.power_read_at_monotonic
        result = darkfield_recovery_test.command_on(
            controller, field_common.Deadline(10.0), "mock_on"
        )
        self.assertTrue(result["confirmed"])
        self.assertTrue(result["power_zero_readback_confirmed"])
        self.assertTrue(result["fresh_zero"]["fresh_transaction"])
        self.assertNotEqual(before_stamp, controller.power_read_at_monotonic)

        stale = make_controller([0, None])
        initial2 = field_common.independent_off(stale, "initial2")
        self.assertTrue(initial2["both_confirmed"])
        stale_stamp = stale.power_read_at_monotonic
        result2 = darkfield_recovery_test.command_on(
            stale, field_common.Deadline(10.0), "mock_stale_on"
        )
        self.assertTrue(result2["confirmed"])
        self.assertFalse(result2["power_zero_readback_confirmed"])
        self.assertEqual(stale_stamp, stale.power_read_at_monotonic)
        self.assertFalse(result2["fresh_zero"]["zero_confirmed"])

    def test_planned_budgets_include_fresh_readback_baseline_and_settle(self):
        expected = {
            ("post", 80): (56.04, 26.08),
            ("post", 100): (59.04, 29.08),
            ("power_zero", 80): (93.16, 77.58),
            ("power_zero", 100): (111.16, 95.58),
            ("full_off_restart", 80): (136.4, 36.08),
            ("full_off_restart", 100): (154.4, 42.08),
        }
        for power in (80, 100):
            post_args = types.SimpleNamespace(**post_off_frame_stats.DEFAULTS)
            post_args.power = power
            key = ("post", power)
            total, on_time = expected[key]
            self.assertAlmostEqual(
                post_off_frame_stats.planned_seconds(post_args), total, places=6
            )
            self.assertAlmostEqual(
                post_off_frame_stats.planned_on_seconds(post_args), on_time, places=6
            )
        for mode in ("power_zero", "full_off_restart"):
            for power in (80, 100):
                args = types.SimpleNamespace(**darkfield_recovery_test.DEFAULTS)
                args.power = power
                args.mode = mode
                total, on_time = expected[(mode, power)]
                self.assertAlmostEqual(
                    darkfield_recovery_test.planned_seconds(args), total, places=6
                )
                self.assertAlmostEqual(
                    darkfield_recovery_test.planned_on_seconds(args), on_time, places=6
                )

    def test_darkfield_requires_at_least_three_cycles_for_repeatability(self):
        with tempfile.TemporaryDirectory() as tmp, \
             contextlib.redirect_stderr(io.StringIO()):
            args = [
                "--out", str(Path(tmp) / "out"), "--power", "80",
                "--min-repeat-cycles", "2",
            ]
            with self.assertRaises(SystemExit):
                darkfield_recovery_test.main(args)

    def test_deadline_sleep_does_not_shorten_and_preflight_reserves_cleanup(self):
        clock = FakeClock()
        with mock.patch.object(field_common, "time", clock):
            deadline = field_common.Deadline(10.0)
            clock.t = 9.0
            with self.assertRaises(field_common.DeadlineExceeded):
                deadline.sleep(2.0, "mock sleep")
            self.assertEqual(clock.t, 9.0)  # never shortened sleep then continued
            clock.t = 0.0
            deadline2 = field_common.Deadline(10.0)
            clock.t = 3.0
            with self.assertRaises(field_common.DeadlineReserveExceeded):
                field_common.require_operation_window(
                    deadline2, None, 1.0, "mock op",
                    cleanup_reserve_s=post_off_frame_stats.CLEANUP_RESERVE_S,
                )

    def test_on_time_reserve_blocks_ramp_before_power_step(self):
        clock = FakeClock()
        checkout = mock.Mock(return_value={"confirmed": True})
        with mock.patch.object(field_common, "time", clock), \
             mock.patch.object(
                 darkfield_recovery_test, "checkout_power_step", checkout
             ):
            deadline = field_common.Deadline(180.0)
            guard = field_common.OnTimeGuard(75.0)
            guard.start("mock_ramp")
            clock.t = 74.8
            records = []
            with self.assertRaises(field_common.OnTimeExceeded):
                darkfield_recovery_test.ramp_to(
                    None, 80, [0, 30, 50, 80], 2.0, deadline, records,
                    "up", 3, guard,
                )
            self.assertEqual(records, [])
            self.assertEqual(clock.t, 74.8)
            checkout.assert_not_called()

    def test_on_time_reserve_blocks_capture_before_settle(self):
        clock = FakeClock()
        capture = mock.Mock(return_value=1)
        with mock.patch.object(field_common, "time", clock), \
             mock.patch.object(darkfield_recovery_test, "capture_for", capture):
            deadline = field_common.Deadline(180.0)
            guard = field_common.OnTimeGuard(75.0)
            guard.start("mock_capture")
            clock.t = 74.8
            with self.assertRaises(field_common.OnTimeExceeded):
                darkfield_recovery_test.capture_phase(
                    None, deadline, "mock_phase", 1.0, 0.5, [], guard
                )
            self.assertEqual(clock.t, 74.8)
            capture.assert_not_called()

    def test_total_budget_reserve_blocks_ramp_and_capture_before_sleep(self):
        clock = FakeClock()
        checkout = mock.Mock(return_value={"confirmed": True})
        capture = FakeCapture()
        with mock.patch.object(field_common, "time", clock), \
             mock.patch.object(
                 darkfield_recovery_test, "checkout_power_step", checkout
             ):
            deadline = field_common.Deadline(10.0)
            guard = field_common.OnTimeGuard(100.0)
            guard.start("mock_total")
            clock.t = 1.0
            records = []
            with self.assertRaises(field_common.DeadlineExceeded):
                darkfield_recovery_test.ramp_to(
                    None, 80, [0, 30, 50, 80], 2.0, deadline, records,
                    "up", 3, guard,
                )
            self.assertEqual(clock.t, 1.0)
            checkout.assert_not_called()

            clock2 = FakeClock()
            with mock.patch.object(field_common, "time", clock2):
                deadline2 = field_common.Deadline(9.0)
                guard2 = field_common.OnTimeGuard(100.0)
                guard2.start("mock_total_capture")
                clock2.t = 1.0
                with self.assertRaises(field_common.DeadlineExceeded):
                    darkfield_recovery_test.capture_phase(
                        None, deadline2, "mock_phase", 1.0, 0.5, [], guard2
                    )
                self.assertEqual(clock2.t, 1.0)
                self.assertEqual(capture.errors, [])

    def test_post_wait_window_preflight_blocks_before_waiting(self):
        clock = FakeClock()
        capture = FakeCapture()
        with mock.patch.object(field_common, "time", clock):
            deadline = field_common.Deadline(180.0)
            guard = field_common.OnTimeGuard(75.0)
            guard.start("mock_wait")
            clock.t = 74.8
            with self.assertRaises(field_common.OnTimeExceeded):
                post_off_frame_stats.wait_window(
                    deadline, 1.0, capture, "mock window", guard
                )
            self.assertEqual(clock.t, 74.8)

        clock2 = FakeClock()
        with mock.patch.object(field_common, "time", clock2):
            deadline2 = field_common.Deadline(9.0)
            guard2 = field_common.OnTimeGuard(100.0)
            guard2.start("mock_wait_total")
            clock2.t = 2.0
            with self.assertRaises(field_common.DeadlineExceeded):
                post_off_frame_stats.wait_window(
                    deadline2, 1.0, capture, "mock window total", guard2
                )
            self.assertEqual(clock2.t, 2.0)

    def test_preflight_failure_enters_cleanup_and_confirmed_off_is_recorded(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                laser = ClockAdvancingLaser(clock, advance_to=74.8)
                out = Path(tmp) / "out"
                with mock.patch.object(field_common, "time", clock):
                    if entry == "post":
                        rc, summary = self._run_post(
                            out, laser=laser, capture=FakeCapture(),
                            deadline_cls=field_common.Deadline,
                            extra=["--max-on-s", "75"],
                        )
                    else:
                        rc, summary = self._run_dark(
                            out, laser=laser,
                            capture_fn=FakeDarkfieldCapture([200.0]),
                            cycles=1, mode="power_zero",
                            deadline_cls=field_common.Deadline,
                            extra=["--max-on-s", "75"],
                        )
                self.assertNotEqual(rc, 0)
                self.assertEqual(laser.on_calls, 1)
                self.assertFalse(any(
                    c[0] == "set_power" and c[1] != 0 for c in laser.calls
                ))
                self.assertGreaterEqual(laser.off_calls, 2)
                self.assertEqual(laser.off_clock_times[-1], 74.8)
                self.assertTrue(
                    summary["events"]["final_cleanup"]["off_confirmed"]
                )
                self.assertTrue(
                    summary["checks"]["safety"]["final_cleanup"]
                )
                self.assertIn("insufficient continuous-on time", summary["error"])
                self.assertIn("cleanup reserve", summary["error"])
                self.assertTrue(summary["actual_laser_on_duration_known"])

    def test_unconfirmed_off_marks_actual_on_duration_unknown(self):
        scenarios = (
            ("post", [True, False, True]),
            ("dark", [True, False, True]),
        )
        for entry, off_plan in scenarios:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(off_plan=off_plan)
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]),
                        cycles=1, mode="full_off_restart",
                    )
                self.assertNotEqual(rc, 0)
                self.assertTrue(
                    summary["events"]["final_cleanup"]["off_confirmed"]
                )
                self.assertFalse(summary["actual_laser_on_duration_known"])
                self.assertIsNone(summary["actual_laser_on_duration_s"])
                self.assertIsNone(summary["actual_laser_total_on_s"])
                self.assertFalse(
                    summary["on_time"]["actual_laser_on_duration_known"]
                )
                self.assertIsNone(summary["on_time"]["actual_laser_on_duration_s"])
                self.assertTrue(summary["laser_off_confirmation_gaps"])
                self.assertIn(
                    "actual duration unknown",
                    summary["actual_laser_on_duration_note"],
                )
                self.assertFalse(summary["checks"]["safety"]["within_max_on"])

    def test_fresh_zero_rejects_mixed_power_frames_both_orders_and_valid_control(self):
        from laser_controller import (
            CMD_POWER,
            LASER_OFF_FRAME,
            LASER_OFF_DATA,
            LASER_ON_FRAME,
            LASER_ON_DATA,
            STATUS_QUERY_FRAME,
            LaserController,
        )

        def power_frame(value):
            body = bytes([1, CMD_POWER, 1, value])
            return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])

        def state_frame(value):
            body = bytes([1, 0x02, 1, value])
            return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])

        def make_controller(power_batches):
            controller = LaserController()
            controller.action_settle_s = 0.0
            controller.status_interval_s = 0.0
            controller.status_wait_s = 0.0
            controller.status_queries_per_attempt = 1
            controller.stable_reads_required = 1
            state = {"value": LASER_OFF_DATA}
            batches = [list(b) for b in power_batches]

            def send(frame, wait_s=0):
                if frame == LASER_ON_FRAME:
                    state["value"] = LASER_ON_DATA
                if frame == LASER_OFF_FRAME:
                    state["value"] = LASER_OFF_DATA
                if len(frame) > 3 and frame[3] == CMD_POWER:
                    frames = batches.pop(0) if batches else []
                elif frame == STATUS_QUERY_FRAME:
                    frames = [state_frame(state["value"])]
                else:
                    frames = []
                controller._update_state(frames)
                return frames

            controller._send = send
            return controller

        valid0 = power_frame(0)
        bad_checksum = bytes.fromhex("AA 55 01 08 01 50 00 0D")
        for label, second_batch in (
            ("valid_then_bad", [valid0, bad_checksum]),
            ("bad_then_valid", [bad_checksum, valid0]),
        ):
            with self.subTest(order=label):
                controller = make_controller([[valid0], second_batch])
                initial = field_common.independent_off(controller, "initial")
                self.assertTrue(initial["both_confirmed"])
                before = controller.power_read_at_monotonic
                result = field_common.verify_fresh_zero_after_on(
                    controller, field_common.Deadline(10.0), label
                )
                self.assertFalse(result["zero_confirmed"])
                self.assertEqual(len(result["invalid_power_frames"]), 1)
                self.assertTrue(result["power_batch_invalid"])
                self.assertFalse(controller.power_query_valid)
                self.assertFalse(controller.last_power_transaction["readback_valid"])
                self.assertEqual(before, controller.power_read_at_monotonic)

        with self.subTest(order="pure_valid_control"):
            controller = make_controller([[valid0], [valid0]])
            initial = field_common.independent_off(controller, "initial")
            self.assertTrue(initial["both_confirmed"])
            before = controller.power_read_at_monotonic
            result = field_common.verify_fresh_zero_after_on(
                controller, field_common.Deadline(10.0), "pure_valid"
            )
            self.assertTrue(result["zero_confirmed"])
            self.assertEqual(result["invalid_power_frames"], [])
            self.assertFalse(result["power_batch_invalid"])
            self.assertTrue(controller.power_query_valid)
            self.assertNotEqual(before, controller.power_read_at_monotonic)

    def test_mixed_power_frames_rejected_in_fresh_zero_ramp_and_cleanup(self):
        for entry in ("post", "dark"):
            with self.subTest(entry=entry, stage="fresh/cleanup"), \
                 tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(invalid_power_percent_after_on=(0,))
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                    laser_event = summary["events"]["laser_on"]
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]), cycles=1,
                    )
                    laser_event = summary["events"]["laser_on"][0]
                fresh = laser_event["fresh_zero"]
                self.assertNotEqual(rc, 0)
                self.assertEqual(laser.on_calls, 1)
                self.assertFalse(fresh["zero_confirmed"])
                self.assertTrue(fresh["invalid_power_frames"])
                self.assertTrue(fresh["power_batch_invalid"])
                self.assertTrue(
                    summary["events"]["final_cleanup"]["off_confirmed"]
                )
                self.assertFalse(
                    summary["events"]["final_cleanup"]["zero_confirmed"]
                )
                self.assertGreaterEqual(laser.off_calls, 2)
                self.assertFalse(any(
                    c[0] == "set_power" and c[1] != 0 for c in laser.calls
                ))

            with self.subTest(entry=entry, stage="ramp"), \
                 tempfile.TemporaryDirectory() as tmp:
                laser = FakeLaser(invalid_power_percent_after_on=(30,))
                out = Path(tmp) / "out"
                if entry == "post":
                    rc, summary = self._run_post(
                        out, laser=laser, capture=FakeCapture()
                    )
                    ramp_records = summary["events"]["ramp_up"]
                else:
                    rc, summary = self._run_dark(
                        out, laser=laser,
                        capture_fn=FakeDarkfieldCapture([200.0]), cycles=1,
                    )
                    ramp_records = summary["events"]["ramp_steps"]
                self.assertNotEqual(rc, 0)
                self.assertEqual(len(ramp_records), 1)
                record = ramp_records[0]
                self.assertEqual(record["requested"], 30)
                self.assertFalse(record["confirmed"])
                tx = record["transaction"]
                self.assertTrue(tx["response_parse"]["invalid_power_frames"])
                self.assertTrue(tx["power_batch_invalid"])
                self.assertEqual(tx["invalid_power_frame_count"], 1)
                self.assertGreaterEqual(laser.off_calls, 2)
                self.assertFalse(any(
                    c[0] == "set_power" and c[1] in (50, 80)
                    for c in laser.calls
                ))

    def test_roi_absolute_position_and_center_baseline(self):
        camera = FakeRoiCamera(770, 650)
        config = configure_camera(
            camera, shutter="Global", exposure_ms=0.4, period_ms=11.73,
            width=1024, height=1024, offset_x=2, offset_y=82,
        )
        self.assertEqual(config["roi"]["x0"], 770)
        self.assertEqual(config["roi"]["y0"], 650)
        validation = config["roi_validation"]
        self.assertTrue(validation["valid"])
        self.assertEqual(validation["center_baseline_x0"], 768)
        self.assertEqual(validation["center_baseline_y0"], 568)
        self.assertEqual(validation["offset_from_center_x"], 2)
        self.assertEqual(validation["offset_from_center_y"], 82)

    def test_roi_centered_response_rejected_when_offset_requested(self):
        camera = FakeRoiCamera(768, 568)
        with self.assertRaisesRegex(RuntimeError, "ROI absolute origin mismatch"):
            configure_camera(
                camera, shutter="Global", exposure_ms=0.4, period_ms=11.73,
                width=1024, height=1024, offset_x=2, offset_y=82,
            )

    def test_roi_outside_full_sensor_rejected(self):
        camera = FakeRoiCamera(1834, 650)  # inside bounds but not expected for offset
        with self.assertRaisesRegex(RuntimeError, "outside the full sensor"):
            configure_camera(
                camera, shutter="Global", exposure_ms=0.4, period_ms=11.73,
                width=1024, height=1024, offset_x=800, offset_y=82,
            )

    def test_global_formal_roi_role_and_nonfinite_validation(self):
        with tempfile.TemporaryDirectory() as tmp, \
             contextlib.redirect_stderr(io.StringIO()):
            base = ["--out", str(Path(tmp) / "out")]
            with self.assertRaises(SystemExit):
                global_formal_param_check.main(
                    base + ["--roi-role", "formal_optical_path"]
                )
            with self.assertRaises(SystemExit):
                global_formal_param_check.main(base + ["--exposure-ms", "nan"])
            with self.assertRaises(SystemExit):
                global_formal_param_check.main(base + ["--period-ms", "inf"])
        with tempfile.TemporaryDirectory() as tmp, \
             contextlib.redirect_stdout(io.StringIO()):
            rc = global_formal_param_check.main([
                "--out", str(Path(tmp) / "out"),
                "--roi-role", "formal_optical_path",
                "--offset-x", "2", "--offset-y", "82",
            ])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
