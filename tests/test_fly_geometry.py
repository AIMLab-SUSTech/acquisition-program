import types
import unittest

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import main
from fly_geometry import (
    check_axis_travel,
    slow_axis_grid,
    uniform_fast_geometry,
)


class FlyGeometryTests(unittest.TestCase):
    def test_uniform_fast_travel_guard_and_timing(self):
        g = uniform_fast_geometry(5.0, 50.0, 450.0, 0.1)
        d_acc = 50.0 * 50.0 / (2.0 * 450.0)
        self.assertAlmostEqual(g["accel_distance_mm"], d_acc)
        self.assertAlmostEqual(g["travel_mm"], 5.0 + 2.0 * (d_acc + 0.1))
        self.assertAlmostEqual(g["start_mm"], -g["travel_mm"] / 2.0)
        self.assertAlmostEqual(g["end_mm"], g["travel_mm"] / 2.0)
        self.assertAlmostEqual(g["uniform_start_mm"], -2.5)
        self.assertAlmostEqual(g["uniform_end_mm"], 2.5)
        self.assertAlmostEqual(g["line_seconds"], 2 * (50 / 450 + 0.1 / 50) + 5 / 50)
        # guard adds exactly 2*guard to travel and timing
        g0 = uniform_fast_geometry(5.0, 50.0, 450.0, 0.0)
        self.assertAlmostEqual(g["travel_mm"] - g0["travel_mm"], 0.2)
        self.assertAlmostEqual(g["line_seconds"] - g0["line_seconds"], 0.2 / 50.0)

    def test_uniform_geometry_rejects_bad_values(self):
        for args in ((0, 50, 450, .1), (5, 0, 450, .1), (5, 50, 0, .1), (5, 50, 450, -1)):
            with self.assertRaises(ValueError):
                uniform_fast_geometry(*args)

    def test_slow_axis_step_count_rows_and_reverse_symmetry(self):
        s = slow_axis_grid(0.2, 4)
        self.assertEqual(s["lines"], 5)  # step count + 1
        self.assertEqual(len(s["positions_mm"]), 5)
        self.assertAlmostEqual(s["span_mm"], 0.8)
        self.assertAlmostEqual(s["start_mm"], -0.4)
        self.assertAlmostEqual(s["end_mm"], 0.4)
        self.assertAlmostEqual(s["positions_mm"][1] - s["positions_mm"][0], 0.2)
        self.assertTrue(all(a < b for a, b in zip(s["positions_mm"], s["positions_mm"][1:])))
        self.assertAlmostEqual(s["positions_mm"][0], -s["positions_mm"][-1])
        for bad in ((0.2, 0), (-0.1, 4), (float("nan"), 4)):
            with self.assertRaises(ValueError):
                slow_axis_grid(*bad)

    def test_limit_checks_include_both_ends_and_guard_expanded_travel(self):
        ok, _ = check_axis_travel(0.0, 10.0, 0.0, 25.0)
        self.assertFalse(ok)
        ok, _ = check_axis_travel(12.5, 12.5, 0.0, 25.0)
        self.assertTrue(ok)
        ok, _ = check_axis_travel(24.9, 0.2, 0.0, 25.0)
        self.assertFalse(ok)
        ok, _ = check_axis_travel(24.9, 0.05, 0.0, 25.0)
        self.assertTrue(ok)
        # A line whose uniform range fits but guard+accel travel does not must fail.
        g = uniform_fast_geometry(5.0, 50.0, 450.0, 0.1)
        ok, _ = check_axis_travel(2.0, g["travel_mm"] / 2.0, 0.0, 5.0)
        self.assertFalse(ok)
        ok, _ = check_axis_travel(5.4, g["travel_mm"] / 2.0, 0.0, 10.8)
        self.assertTrue(ok)
        self.assertFalse(check_axis_travel(1.0, -0.1, 0.0, 10.0)[0])

    def test_speed_apply_and_restore_calls_both_parameters(self):
        calls = []
        class FakeMotion:
            def set_axis_velocity(self, axis, value):
                calls.append(("vel", axis, value))
            def set_axis_acceleration(self, axis, value):
                calls.append(("acc", axis, value))
        w = types.SimpleNamespace(
            motion=FakeMotion(), fly_axis=1, speed_mm_s=50.0,
            uniform_mode=True, accel_mm_s2=450.0,
            _prev_velocity=2.5, _prev_accel=600.0,
            log_signal=types.SimpleNamespace(emit=lambda *a: None),
        )
        w._apply_fly_speed = types.MethodType(main.FlyScanWorker._apply_fly_speed, w)
        w._restore_fly_speed = types.MethodType(main.FlyScanWorker._restore_fly_speed, w)
        w._apply_fly_speed()
        self.assertEqual(calls, [("vel", 1, 50.0), ("acc", 1, 450.0)])
        calls.clear()
        w._restore_fly_speed()
        self.assertEqual(calls, [("vel", 1, 2.5), ("acc", 1, 600.0)])

    def test_restore_attempts_acceleration_even_if_velocity_fails(self):
        calls = []
        class FakeMotion:
            def set_axis_velocity(self, axis, value):
                calls.append(("vel", value))
                if value == 2.5:
                    raise RuntimeError("velocity restore failed")
            def set_axis_acceleration(self, axis, value):
                calls.append(("acc", value))
        w = types.SimpleNamespace(
            motion=FakeMotion(), fly_axis=0,
            uniform_mode=True, _prev_velocity=2.5, _prev_accel=10.0,
            log_signal=types.SimpleNamespace(emit=lambda *a: None),
        )
        w._restore_fly_speed = types.MethodType(main.FlyScanWorker._restore_fly_speed, w)
        w._restore_fly_speed()
        self.assertEqual(calls, [("vel", 2.5), ("acc", 10.0)])

    def test_worker_exception_restores_speed_and_acceleration_in_finally(self):
        from PyQt6.QtCore import QCoreApplication
        app = QCoreApplication.instance() or QCoreApplication([])
        calls = []

        class Cam:
            def set_trigger_mode(self, mode):
                raise RuntimeError("simulated camera failure")

        class Mot:
            def get_position(self, axis):
                return 0.0
            def axis_velocity(self, axis):
                return 2.5
            def axis_accel(self, axis):
                return 450.0
            def set_axis_velocity(self, axis, value):
                calls.append(("vel", value))
            def set_axis_acceleration(self, axis, value):
                calls.append(("acc", value))
            def abort_axis(self, axis):
                calls.append(("abort", axis))
            def move_to(self, *a, **k):
                calls.append(("move", a, k))

        w = main.FlyScanWorker(
            camera=Cam(), motion=Mot(), scanner=None,
            exposure_time_ms=0.4, crop_params=(4, 4, 0, 0),
            fly_axis=1, speed_mm_s=50, uniform_mode=True,
            fast_range_mm=1.0, slow_step_mm=0.1, slow_steps=1,
            accel_mm_s2=450.0, guard_mm=0.1,
        )
        w.run()
        # Exception in camera setup still runs finally: abort + restore,
        # including acceleration, before returning to origin.
        self.assertIn(("abort", 1), calls)
        self.assertIn(("vel", 2.5), calls)
        self.assertIn(("acc", 450.0), calls)
        self.assertTrue(w.is_running)

    def test_nonuniform_mode_does_not_touch_acceleration(self):
        calls = []
        class FakeMotion:
            def set_axis_velocity(self, axis, value):
                calls.append(("vel", value))
            def set_axis_acceleration(self, axis, value):
                calls.append(("acc", value))
        w = types.SimpleNamespace(
            motion=FakeMotion(), fly_axis=0, speed_mm_s=2.5,
            uniform_mode=False, accel_mm_s2=0.0,
            _prev_velocity=1.0, _prev_accel=None,
            log_signal=types.SimpleNamespace(emit=lambda *a: None),
        )
        w._apply_fly_speed = types.MethodType(main.FlyScanWorker._apply_fly_speed, w)
        w._restore_fly_speed = types.MethodType(main.FlyScanWorker._restore_fly_speed, w)
        w._apply_fly_speed()
        w._restore_fly_speed()
        self.assertEqual(calls, [("vel", 2.5), ("vel", 1.0)])


if __name__ == "__main__":
    unittest.main()
