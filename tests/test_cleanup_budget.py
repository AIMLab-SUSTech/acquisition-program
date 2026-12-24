import sys
import types
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
TOOLS_DIR = APP_DIR / "tools"
for p in (str(APP_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import darkfield_recovery_test  # noqa: E402
import laser_camera_field_common as field_common  # noqa: E402
import laser_controller as lc  # noqa: E402
import laser_timing  # noqa: E402
import post_off_frame_stats  # noqa: E402


class MockClock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += float(seconds)


def _power_frame(value):
    body = bytes([1, lc.CMD_POWER, 1, value])
    return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])


def _off_state_frame():
    body = bytes([1, 0x02, 1, lc.LASER_OFF_DATA])
    return b"\xaa\x55" + body + bytes([(-sum(body)) % 256, 13])


def _run_independent_off(success, io_overhead=0.0, extra_overhead=0.0):
    """Simulate controller waits only, optionally adding I/O/schedule time."""
    device = lc.LaserController()
    clock = MockClock()
    queries = []
    pending_extra = {"value": float(extra_overhead)}

    def simulated_send(frame, wait_s=0.0):
        clock.sleep(float(wait_s) + float(io_overhead))
        frames = []
        if len(frame) > 3 and frame[3] == lc.CMD_POWER:
            frames = [_power_frame(0)]
        if frame == lc.STATUS_QUERY_FRAME:
            queries.append(clock.t)
            if success and len(queries) >= 8:
                frames = [_off_state_frame()]
        if pending_extra["value"]:
            clock.t += pending_extra["value"]
            pending_extra["value"] = 0.0
        device._update_state(frames)
        return frames

    device._send = simulated_send
    fake_time = types.SimpleNamespace(
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        perf_counter=clock.monotonic,
        time=clock.monotonic,
    )
    with mock.patch.object(lc, "time", fake_time):
        result = field_common.independent_off(device, "offline-retries")
    return result, clock.t, queries


class CleanupBudgetTests(unittest.TestCase):
    def test_cleanup_budget_derived_from_controller_and_shared(self):
        timing = laser_timing.cleanup_budget_breakdown()
        self.assertEqual(timing["action_attempts"], 3)
        self.assertEqual(timing["status_queries_per_attempt"], 3)
        self.assertEqual(timing["status_query_count"], 9)
        self.assertEqual(timing["transaction_count"], 13)
        self.assertEqual(timing["stable_reads_required"], 2)
        self.assertAlmostEqual(timing["controller_wait_s"], 7.28, places=6)
        self.assertAlmostEqual(timing["serial_io_s"], 1.30, places=6)
        self.assertAlmostEqual(timing["scheduling_s"], 0.50, places=6)
        self.assertAlmostEqual(timing["capture_read_s"], 0.50, places=6)
        self.assertAlmostEqual(timing["total_s"], 9.58, places=6)
        self.assertGreater(timing["total_s"], timing["controller_wait_s"])

        controller = lc.LaserController()
        self.assertEqual(controller.cleanup_timing(), timing)
        for module in (post_off_frame_stats, darkfield_recovery_test):
            self.assertEqual(module.CLEANUP_TIMING, timing)
            self.assertEqual(module.CLEANUP_RESERVE_S, timing["total_s"])
        self.assertEqual(
            post_off_frame_stats.BUDGET["initial_off"], timing["total_s"]
        )
        self.assertEqual(
            post_off_frame_stats.BUDGET["direct_off"], timing["total_s"]
        )
        self.assertEqual(
            post_off_frame_stats.BUDGET["final_cleanup"], timing["total_s"]
        )
        for key in ("initial_off", "full_off", "final_cleanup"):
            self.assertEqual(
                darkfield_recovery_test.BUDGET[key], timing["total_s"]
            )

        shorter = lc.LaserController()
        shorter.action_attempts = 1
        shorter_timing = shorter.cleanup_timing()
        self.assertLess(shorter_timing["total_s"], timing["total_s"])
        self.assertLess(
            shorter_timing["controller_wait_s"], timing["controller_wait_s"]
        )

    def test_last_success_and_all_fail_retry_timing_fit_budget(self):
        last_success, elapsed_ok, queries_ok = _run_independent_off(True)
        self.assertTrue(last_success["both_confirmed"])
        self.assertTrue(last_success["zero_confirmed"])
        self.assertTrue(last_success["off_confirmed"])
        self.assertEqual(len(queries_ok), 9)
        self.assertAlmostEqual(elapsed_ok, 7.16, places=6)
        self.assertLess(elapsed_ok, darkfield_recovery_test.CLEANUP_RESERVE_S)

        all_fail, elapsed_fail, queries_fail = _run_independent_off(False)
        self.assertFalse(all_fail["both_confirmed"])
        self.assertTrue(all_fail["zero_confirmed"])
        self.assertFalse(all_fail["off_confirmed"])
        self.assertEqual(len(queries_fail), 9)
        self.assertAlmostEqual(elapsed_fail, 7.28, places=6)
        self.assertLess(elapsed_fail, darkfield_recovery_test.CLEANUP_RESERVE_S)

    def test_cleanup_budget_covers_io_scheduling_and_capture_allowance(self):
        reserve = post_off_frame_stats.CLEANUP_RESERVE_S
        result, elapsed, queries = _run_independent_off(
            False,
            io_overhead=laser_timing.SERIAL_IO_OVERHEAD_PER_TRANSACTION_S,
            extra_overhead=(
                laser_timing.SCHEDULING_OVERHEAD_S
                + laser_timing.CAPTURE_FRAME_READ_ALLOWANCE_S
            ),
        )
        self.assertFalse(result["both_confirmed"])
        self.assertFalse(result["off_confirmed"])
        self.assertEqual(len(queries), 9)
        self.assertAlmostEqual(elapsed, reserve, places=6)
        self.assertLessEqual(elapsed, reserve + 1e-9)

    def test_critical_budget_exact_fits_and_just_below_rejects(self):
        reserve = darkfield_recovery_test.CLEANUP_RESERVE_S
        need = 2.0
        boundary = need + reserve
        clock = MockClock()
        with mock.patch.object(field_common, "time", clock):
            deadline = field_common.Deadline(boundary)
            guard = field_common.OnTimeGuard(boundary)
            guard.start("critical")
            field_common.require_operation_window(
                deadline, guard, need, "exact boundary",
                cleanup_reserve_s=reserve,
            )
            clock.t = 0.001
            with self.assertRaises(field_common.DeadlineReserveExceeded):
                field_common.require_operation_window(
                    deadline, guard, need, "just below",
                    cleanup_reserve_s=reserve,
                )

        clock2 = MockClock()
        with mock.patch.object(field_common, "time", clock2):
            guard2 = field_common.OnTimeGuard(boundary)
            guard2.start("critical_on")
            guard2.require(need, "exact on boundary", reserve_s=reserve)
            clock2.t = 0.001
            with self.assertRaises(field_common.OnTimeReserveExceeded):
                guard2.require(need, "just below on", reserve_s=reserve)

    def test_cleanup_retry_failure_marks_actual_duration_unknown(self):
        failed, elapsed, queries = _run_independent_off(False)
        self.assertEqual(len(queries), 9)
        self.assertFalse(failed["off_confirmed"])
        assessment = field_common.assess_actual_on_duration(
            {"max_episode_s": elapsed, "total_s": elapsed},
            [{"label": "on", "confirmed": True}],
            [failed],
            final_cleanup=failed,
            final_cleanup_required=True,
        )
        self.assertFalse(assessment["actual_laser_on_duration_known"])
        self.assertIsNone(assessment["actual_laser_on_duration_s"])
        self.assertIsNone(assessment["actual_laser_total_on_s"])
        self.assertIn("offline-retries", assessment["laser_off_confirmation_gaps"])
        self.assertIn("actual duration unknown",
                      assessment["actual_laser_on_duration_note"])


if __name__ == "__main__":
    unittest.main()
