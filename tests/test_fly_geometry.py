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


def bind_motion_methods(w):
    for name in (
        "_motion_param_close", "_mark_motion_untrusted",
        "_read_exact_velocity", "_read_exact_accel",
        "_apply_uniform_motion_params", "_rollback_uniform_params",
        "_apply_fly_speed", "_restore_fly_speed",
    ):
        fn = getattr(main.FlyScanWorker, name)
        if name == "_motion_param_close":
            setattr(w, name, fn)  # staticmethod: no self binding
        else:
            setattr(w, name, types.MethodType(fn, w))
    return w


def worker_stub(motion, **over):
    w = types.SimpleNamespace(
        motion=motion, fly_axis=1, speed_mm_s=50.0,
        is_swap=False, _x_axis=0, _y_axis=1,
        uniform_mode=True, accel_mm_s2=450.0,
        _prev_velocity=2.5, _prev_accel=600.0,
        _uniform_params_touched=False, _uniform_restore_error="",
        _restore_failed=False, _restore_error="",
        _applied_speed_mm_s=None, _applied_accel_mm_s2=None,
        log_signal=types.SimpleNamespace(emit=lambda *a: None),
    )
    w.__dict__.update(over)
    return bind_motion_methods(w)


class FakeMotion:
    def __init__(self, velocity=2.5, accel=600.0):
        self.velocity = velocity
        self.accel = accel
        self.calls = []
        self.untrusted = False
        self.untrusted_reason = ""

    def axis_velocity(self, axis):
        return self.velocity

    def axis_accel_exact(self, axis):
        return self.accel

    def axis_accel(self, axis):
        return self.accel

    def axis_limits(self, axis):
        return (0.0, 100.0)

    def set_axis_velocity(self, axis, value):
        self.calls.append(("vel", value))
        self.velocity = value
        return True

    def set_axis_acceleration(self, axis, value):
        self.calls.append(("acc", value))
        self.accel = value
        return True

    def mark_motion_params_untrusted(self, reason):
        self.untrusted = True
        self.untrusted_reason = str(reason)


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
        m = FakeMotion()
        w = worker_stub(m)
        w._apply_fly_speed()
        self.assertEqual(m.calls, [("vel", 50.0), ("acc", 450.0)])
        self.assertTrue(w._uniform_params_touched)
        m.calls.clear()
        self.assertTrue(w._restore_fly_speed())
        self.assertEqual(m.calls, [("vel", 2.5), ("acc", 600.0)])
        self.assertFalse(w._restore_failed)

    def test_apply_rolls_back_when_speed_setter_returns_false(self):
        class FailSpeed(FakeMotion):
            def set_axis_velocity(self, axis, value):
                self.calls.append(("vel", value))
                if value == 50.0:
                    return False
                self.velocity = value
                return True
        m = FailSpeed()
        w = worker_stub(m)
        with self.assertRaises(RuntimeError) as cm:
            w._apply_fly_speed()
        self.assertIn("设置速度返回 False", str(cm.exception))
        self.assertIn(("vel", 2.5), m.calls)
        self.assertIn(("acc", 600.0), m.calls)
        self.assertEqual(m.velocity, 2.5)
        self.assertEqual(m.accel, 600.0)
        self.assertFalse(w._uniform_params_touched)
        self.assertFalse(m.untrusted)

    def test_apply_rolls_back_on_velocity_clamp_and_accel_failure(self):
        class ClampSpeed(FakeMotion):
            def set_axis_velocity(self, axis, value):
                self.calls.append(("vel", value))
                self.velocity = 49.9 if value == 50.0 else value
                return True
        m = ClampSpeed()
        w = worker_stub(m)
        with self.assertRaises(RuntimeError) as cm:
            w._apply_fly_speed()
        self.assertIn("速度回读不一致", str(cm.exception))
        self.assertIn(("vel", 2.5), m.calls)
        self.assertEqual(m.velocity, 2.5)

        class FailAccel(FakeMotion):
            def set_axis_acceleration(self, axis, value):
                self.calls.append(("acc", value))
                if value == 450.0:
                    return False
                self.accel = value
                return True
        m2 = FailAccel()
        w2 = worker_stub(m2)
        with self.assertRaises(RuntimeError) as cm2:
            w2._apply_fly_speed()
        self.assertIn("设置加速度返回 False", str(cm2.exception))
        self.assertEqual(m2.velocity, 2.5)
        self.assertEqual(m2.accel, 600.0)
        self.assertIn(("vel", 2.5), m2.calls)
        self.assertIn(("acc", 600.0), m2.calls)

        class ClampAccel(FakeMotion):
            def set_axis_acceleration(self, axis, value):
                self.calls.append(("acc", value))
                self.accel = 400.0 if value == 450.0 else value
                return True
        m3 = ClampAccel()
        w3 = worker_stub(m3)
        with self.assertRaises(RuntimeError) as cm3:
            w3._apply_fly_speed()
        self.assertIn("加速度回读不一致", str(cm3.exception))
        self.assertEqual(m3.accel, 600.0)

    def test_apply_rejects_missing_old_values_setter_or_readback(self):
        m = FakeMotion(velocity=2.5, accel=600.0)
        w = worker_stub(m, _prev_velocity=None)
        with self.assertRaises(RuntimeError):
            w._apply_fly_speed()
        self.assertEqual(m.calls, [])

        class NoSetter(FakeMotion):
            set_axis_velocity = None
        w2 = worker_stub(NoSetter())
        with self.assertRaises(RuntimeError):
            w2._apply_fly_speed()

        class NoAccelRead(FakeMotion):
            def axis_accel_exact(self, axis):
                return None
        m3 = NoAccelRead()
        w3 = worker_stub(m3)
        with self.assertRaises(RuntimeError) as cm:
            w3._apply_fly_speed()
        self.assertIn("读取当前飞扫加速度失败", str(cm.exception))
        self.assertEqual(m3.velocity, 2.5)

        class NoInitialRead(FakeMotion):
            def axis_velocity(self, axis):
                raise RuntimeError("read failed")
        w4 = worker_stub(NoInitialRead())
        with self.assertRaises(RuntimeError) as cm4:
            w4._read_exact_velocity()
        self.assertIn("读取当前飞扫速度失败", str(cm4.exception))

    def test_restore_failure_is_explicit_and_marks_motion_untrusted(self):
        class FailRestore(FakeMotion):
            def set_axis_velocity(self, axis, value):
                self.calls.append(("vel", value))
                if value == 2.5:
                    raise RuntimeError("velocity restore failed")
                self.velocity = value
                return True
        m = FailRestore()
        w = worker_stub(m, _uniform_params_touched=True)
        self.assertFalse(w._restore_fly_speed())
        self.assertTrue(w._restore_failed)
        self.assertIn("恢复速度/加速度失败", w._restore_error)
        self.assertTrue(m.untrusted)
        self.assertIn("恢复", m.untrusted_reason)
        # Acceleration restore is still attempted after velocity failure.
        self.assertIn(("vel", 2.5), m.calls)
        self.assertIn(("acc", 600.0), m.calls)

    def _run_uniform_worker_with_motion_failure(self, fail_restore=False,
                                                is_swap=False, logical_axis=1):
        from PyQt6.QtCore import QCoreApplication
        app = QCoreApplication.instance() or QCoreApplication([])
        logs = []

        class Cam:
            def set_trigger_mode(self, mode):
                pass
            def set_ex_time(self, seconds):
                pass
            def get_frame_period(self):
                return 0.0117
            def flush_image_queue(self):
                pass
            def read_newest_image(self):
                return None

        class Mot(FakeMotion):
            def __init__(self):
                super().__init__()
                self.axis_calls = []
            def get_position(self, axis):
                return 10.0
            def move_to(self, *a, **k):
                raise RuntimeError("simulated motion failure after parameter setup")
            def abort_axis(self, axis):
                self.calls.append(("abort", axis))
            def set_axis_velocity(self, axis, value):
                self.axis_calls.append(("vel", axis, value))
                self.calls.append(("vel", value))
                if (fail_restore and value == 2.5) or value == 50.0:
                    if value == 50.0:
                        self.velocity = value
                        return True
                    raise RuntimeError("simulated restore failure")
                self.velocity = value
                return True
            def set_axis_acceleration(self, axis, value):
                self.axis_calls.append(("acc", axis, value))
                self.calls.append(("acc", value))
                self.accel = value
                return True

        m = Mot()
        w = main.FlyScanWorker(
            camera=Cam(), motion=m, scanner=types.SimpleNamespace(step=0.1),
            exposure_time_ms=0.4, crop_params=(4, 4, 0, 0),
            axis_mapping=(is_swap, False, False),
            fly_axis=logical_axis, speed_mm_s=50, uniform_mode=True,
            fast_range_mm=1.0, slow_step_mm=0.1, slow_steps=1,
            accel_mm_s2=450.0, guard_mm=0.1,
        )
        w.log_signal.connect(lambda msg, level: logs.append((level, msg)))
        w.run()
        return w, m, logs

    def test_worker_swap_exception_restores_the_same_physical_fly_axis(self):
        w, m, _ = self._run_uniform_worker_with_motion_failure(
            is_swap=True, logical_axis=0
        )
        # logical X with swap -> physical axis 1; restore must also target 1.
        self.assertEqual({axis for _kind, axis, _v in m.axis_calls}, {1})
        self.assertIn(("vel", 1, 50.0), m.axis_calls)
        self.assertIn(("acc", 1, 450.0), m.axis_calls)
        self.assertIn(("vel", 1, 2.5), m.axis_calls)
        self.assertIn(("acc", 1, 600.0), m.axis_calls)
        self.assertEqual(m.velocity, 2.5)
        self.assertEqual(m.accel, 600.0)

    def test_worker_exception_after_apply_restores_speed_and_accel_in_finally(self):
        w, m, _ = self._run_uniform_worker_with_motion_failure()
        self.assertIn(("vel", 50.0), m.calls)
        self.assertIn(("acc", 450.0), m.calls)
        self.assertIn(("vel", 2.5), m.calls)
        self.assertIn(("acc", 600.0), m.calls)
        self.assertIn(("abort", 1), m.calls)
        self.assertEqual(m.velocity, 2.5)
        self.assertEqual(m.accel, 600.0)
        self.assertFalse(w._restore_failed)

    def test_worker_restore_failure_blocks_following_automatic_motion(self):
        w, m, logs = self._run_uniform_worker_with_motion_failure(fail_restore=True)
        self.assertTrue(w._restore_failed)
        self.assertTrue(m.untrusted)
        self.assertTrue(any(level == "error" and "恢复" in msg for level, msg in logs))
        self.assertTrue(w._restore_error)

    def test_pvt_or_r2_refuses_xy_swap_before_motion(self):
        from PyQt6.QtCore import QCoreApplication
        app = QCoreApplication.instance() or QCoreApplication([])
        results = []
        w = main.PVTFlyScanWorker(
            camera=object(), motion=object(), scanner=object(),
            exposure_time_ms=0.4, crop_params=(4, 4, 0, 0),
            axis_mapping=(True, False, False), fly_axis=1,
            r2_case="R2", uniform_mode=True,
        )
        w.finished_signal.connect(lambda ok, msg: results.append((ok, msg)))
        w.run()
        self.assertFalse(results[0][0])
        self.assertIn("轴交换", results[0][1])
        self.assertIn("尚未启动运动", results[0][1])

    def test_gui_logical_to_physical_axis_mapping(self):
        for is_swap in (False, True):
            stage_widget = types.SimpleNamespace(
                check_swap=types.SimpleNamespace(isChecked=lambda: is_swap)
            )
            w = types.SimpleNamespace(stage_widget=stage_widget)
            self.assertEqual(main.LogicWindow._physical_axis_for_logical(w, 0),
                             1 if is_swap else 0)
            self.assertEqual(main.LogicWindow._physical_axis_for_logical(w, 1),
                             0 if is_swap else 1)

    def test_start_scan_refuses_after_motion_parameter_restore_failure(self):
        errors = []
        w = types.SimpleNamespace(
            _phase_mark=lambda name: None,
            _stage_can_move=lambda: True,
            confirm_directory=lambda: True,
            camera=object(),
            motion=types.SimpleNamespace(
                _acq_motion_params_untrusted=True,
                _acq_motion_params_error="加速度恢复失败",
            ),
            log_error=lambda msg: errors.append(msg),
        )
        main.LogicWindow.start_scan(w)
        self.assertTrue(any("禁止开始新的自动运动" in e for e in errors))
        self.assertTrue(any("加速度恢复失败" in e for e in errors))

    def test_four_axis_mapping_combinations_use_physical_axis_for_params(self):
        class AxisMotion:
            def __init__(self):
                self.v = {0: 2.5, 1: 1.0}
                self.a = {0: 600.0, 1: 10.0}
                self.calls = []
            def axis_velocity(self, axis):
                return self.v[axis]
            def axis_accel_exact(self, axis):
                return self.a[axis]
            def set_axis_velocity(self, axis, value):
                self.calls.append(("vel", axis, value))
                self.v[axis] = value
                return True
            def set_axis_acceleration(self, axis, value):
                self.calls.append(("acc", axis, value))
                self.a[axis] = value
                return True
            def mark_motion_params_untrusted(self, reason):
                pass
            def axis_limits(self, axis):
                return {0: (0.0, 25.0), 1: (0.0, 300.0)}[axis]

        combinations = [(False, 0), (False, 1), (True, 0), (True, 1)]
        seen = []
        for is_swap, logical in combinations:
            with self.subTest(is_swap=is_swap, logical=logical):
                x_axis = 1 if is_swap else 0
                y_axis = 0 if is_swap else 1
                fast_axis = x_axis if logical == 0 else y_axis
                slow_axis = y_axis if logical == 0 else x_axis
                m = AxisMotion()
                w = worker_stub(
                    m, is_swap=is_swap, _x_axis=x_axis, _y_axis=y_axis,
                    fly_axis=logical,
                    _prev_velocity=m.axis_velocity(fast_axis),
                    _prev_accel=m.axis_accel_exact(fast_axis),
                )
                w._apply_fly_speed()
                self.assertIn(("vel", fast_axis, 50.0), m.calls)
                self.assertIn(("acc", fast_axis, 450.0), m.calls)
                self.assertEqual(m.v[fast_axis], 50.0)
                self.assertEqual(m.a[fast_axis], 450.0)
                w._check_uniform_soft_limits = types.MethodType(
                    main.FlyScanWorker._check_uniform_soft_limits, w
                )
                w._check_uniform_soft_limits(fast_axis, slow_axis, 2.0, 2.0, 1.0, 1.0)
                m.calls.clear()
                self.assertTrue(w._restore_fly_speed())
                self.assertIn(("vel", fast_axis, 2.5 if fast_axis == 0 else 1.0), m.calls)
                self.assertIn(("acc", fast_axis, 600.0 if fast_axis == 0 else 10.0), m.calls)
                # The other physical axis must remain untouched.
                other = slow_axis
                self.assertEqual(m.v[other], 2.5 if other == 0 else 1.0)
                seen.append((is_swap, logical, fast_axis))
        self.assertEqual(seen, [(False, 0, 0), (False, 1, 1), (True, 0, 1), (True, 1, 0)])

    def test_uniform_soft_limits_required_and_axis_specific(self):
        class LimitMotion:
            def __init__(self, limits):
                self.limits = limits
            def axis_limits(self, axis):
                return self.limits[axis]

        class NoLimitsMotion:
            pass

        def check(motion, fast_axis, slow_axis, origin_fast=2.0, origin_slow=2.0,
                  half_fast=1.0, half_slow=1.0):
            w = types.SimpleNamespace(motion=motion)
            w._check_uniform_soft_limits = types.MethodType(
                main.FlyScanWorker._check_uniform_soft_limits, w
            )
            w._check_uniform_soft_limits(
                fast_axis, slow_axis, origin_fast, origin_slow, half_fast, half_slow
            )

        good = LimitMotion({0: (0.0, 25.0), 1: (0.0, 300.0)})
        check(good, 0, 1)
        check(good, 1, 0)
        bad = LimitMotion({0: (0.0, 1.0), 1: (0.0, 300.0)})
        with self.assertRaises(RuntimeError) as cm:
            check(bad, 0, 1)
        self.assertIn("物理轴 0", str(cm.exception))
        with self.assertRaises(RuntimeError):
            check(NoLimitsMotion(), 0, 1)
        with self.assertRaises(RuntimeError):
            check(LimitMotion({0: (0.0, None), 1: (0.0, 300.0)}), 0, 1)

    def test_nonuniform_mode_does_not_touch_acceleration(self):
        calls = []
        class FakeMotionNonUniform:
            def set_axis_velocity(self, axis, value):
                calls.append(("vel", value))
            def set_axis_acceleration(self, axis, value):
                calls.append(("acc", value))
        w = types.SimpleNamespace(
            motion=FakeMotionNonUniform(), fly_axis=0, speed_mm_s=2.5,
            is_swap=False, _x_axis=0, _y_axis=1,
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
