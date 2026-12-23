"""XPS-D 外部锁存适配层离线测试（不连接控制器/相机）。

运行：
    python -m unittest discover -s tests -v
或只跑本文件：
    python -m unittest tests.test_sync_xps -v
"""

from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sync.mock_xps import MockXpsTransport  # noqa: E402
from sync.xps_latch import (  # noqa: E402
    LATCH_ROWS_HAVE_TIMESTAMP,
    MAX_EXTERNAL_GATHERING_TYPES,
    XpsDriverTransport,
    XpsExternalLatch,
    XpsLatchAxisCalibration,
    XpsLatchCapacityError,
    XpsLatchConflict,
    XpsLatchError,
    XpsLatchRow,
    XpsLatchStateError,
    XpsLatchTimeout,
    convert_latch_row,
    latch_type_for,
    max_points_for_columns,
    validate_positioners,
)

POS = ("Group2.X", "Group2.Y")
FORBIDDEN_CALLS = {
    "gathering_stop",
    "gathering_stop_and_save",
    "gathering_reset",
    "gathering_run",
    "gathering_run_append",
    "gathering_configuration_set",
    "move_group",
    "group_move_absolute",
    "group_move_relative",
    "group_home_search",
}


class FakeClock:
    """每次读时间或 sleep 都推进，测试超时不需要真实等待。"""

    def __init__(self, step: float = 0.02) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class AdapterTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = MockXpsTransport(positioners=POS)
        self.latch = XpsExternalLatch(self.mock, POS)

    def configure_and_start(self, points: int, **mock_kwargs) -> XpsExternalLatch:
        if mock_kwargs:
            self.mock = MockXpsTransport(positioners=POS, **mock_kwargs)
            self.latch = XpsExternalLatch(self.mock, POS)
        self.latch.configure(points)
        self.latch.start()
        return self.latch

    def assert_no_global_gathering_calls(self) -> None:
        names = {name for name, _ in self.mock.calls}
        self.assertFalse(
            names & FORBIDDEN_CALLS,
            msg=f"适配层调用了不应触碰的接口：{names & FORBIDDEN_CALLS}",
        )


class ConfigureAndRunTests(AdapterTestBase):
    def test_configure_start_read_stop_cleanup_full_flow(self) -> None:
        cap = self.latch.inspect()
        self.assertTrue(cap.readonly)
        self.assertTrue(cap.can_configure, cap.blockers)
        self.assertEqual(
            cap.latch_types,
            (
                "Group2.X.ExternalLatchPosition",
                "Group2.Y.ExternalLatchPosition",
            ),
        )
        self.assertEqual(cap.interpolator_factors, (65536, 65536))

        self.latch.configure(3)
        self.assertEqual(
            self.mock.configured_types,
            (
                "Group2.X.ExternalLatchPosition",
                "Group2.Y.ExternalLatchPosition",
            ),
        )
        event_id = self.latch.start()
        self.assertIsInstance(event_id, int)
        self.assertEqual(
            self.mock.buffer_trigger, ("Immediate", ("0", "0", "0", "0"))
        )
        self.assertEqual(
            self.mock.buffer_action,
            ("ExternalGatheringRun", ("3", "1", "0", "0")),
        )
        self.assertEqual(self.mock.buffer_action[1][1], "1")

        # 3 个触发 → 达到 NbPoints 自动停止
        inserted = self.mock.inject_triggers([("1.25", "-2.5"), ("1.75", "-2.0"), ("2.25", "-1.5")])
        self.assertEqual(inserted, 3)
        self.assertTrue(self.mock.auto_completed)
        self.assertFalse(self.mock.external_running)

        count = self.latch.wait_for_count(3, timeout_s=1.0)
        self.assertEqual((count.current, count.maximum), (3, 3))
        result = self.latch.read_rows(0, 3)
        self.assertTrue(result.complete, result.issues)
        self.assertEqual(result.row_indices, (0, 1, 2))
        self.assertEqual(result.rows[0].raw_x, "1.25")
        self.assertEqual(result.rows[0].raw_y, "-2.5")
        self.assertEqual(result.rows[0].x, 1.25)
        self.assertEqual(result.rows[1].index, 1)

        stop = self.latch.stop_and_save()
        self.assertTrue(stop.stopped and stop.saved)
        self.assertEqual(
            self.mock.saved_rows, ("1.25;-2.5", "1.75;-2.0", "2.25;-1.5")
        )
        report = self.latch.cleanup()
        self.assertTrue(report.ok, report.to_dict())
        self.assertFalse(report.gathering_residual_risk)
        self.assertTrue(report.lease_released)
        self.assertTrue(report.configuration_still_configured)
        self.assert_no_global_gathering_calls()
        self.assertFalse(
            any(
                name == "event_extended_remove" and args == (-1,)
                for name, args in self.mock.calls
            ),
            "绝不能用 EventExtendedRemove(-1)",
        )

    def test_divisor_is_fixed_to_one_and_rejects_other_values(self) -> None:
        with self.assertRaises(ValueError):
            self.latch.configure(10, divisor=2)
        self.assertFalse(
            any(name == "gathering_external_configuration_set" for name, _ in self.mock.calls)
        )
        self.latch.configure(10)
        self.latch.start()
        self.assertEqual(self.mock.buffer_action[1][1], "1")

    def test_validate_positioners_requires_two_distinct_full_names(self) -> None:
        with self.assertRaises(ValueError):
            validate_positioners(("Group.X",))
        with self.assertRaises(ValueError):
            validate_positioners(("Group.X", "Group.X"))
        with self.assertRaises(ValueError):
            validate_positioners(("Group.X", "Group.Y", "Group.Z"))
        with self.assertRaises(ValueError):
            validate_positioners(("Group2.X.ExternalLatchPosition", "Group2.Y"))
        with self.assertRaises(ValueError):
            validate_positioners(("NoDot", "Group.Y"))
        self.assertEqual(validate_positioners(POS), POS)
        self.assertEqual(latch_type_for("Group2.X"), "Group2.X.ExternalLatchPosition")

    def test_capacity_limit_is_conservative_for_two_columns(self) -> None:
        self.assertEqual(max_points_for_columns(2), 499_999)
        self.assertEqual(max_points_for_columns(4), 249_999)
        self.assertEqual(self.latch.max_points, 499_999)
        self.assertEqual(MAX_EXTERNAL_GATHERING_TYPES, 25)

        # 499999 * 2 = 999998 < 1000000：允许配置
        self.latch.configure(499_999)
        self.assertEqual(self.mock.configured_types is not None, True)

        # 500000 * 2 = 1000000：严格解释下拒绝
        for points in (500_000, 1_000_001):
            mock = MockXpsTransport(positioners=POS)
            latch = XpsExternalLatch(mock, POS)
            with self.assertRaises(XpsLatchCapacityError):
                latch.configure(points)
            self.assertIsNone(mock.configured_types)
            self.assertFalse(
                any(
                    name == "gathering_external_configuration_set"
                    for name, _ in mock.calls
                )
            )

        for bad in (0, -1, 1.5, True):
            mock = MockXpsTransport(positioners=POS)
            latch = XpsExternalLatch(mock, POS)
            with self.assertRaises(ValueError):
                latch.configure(bad)  # type: ignore[arg-type]

    def test_read_rows_rejects_shortfall_unless_explicit_partial(self) -> None:
        self.configure_and_start(5)
        self.mock.inject_triggers([("1", "2"), ("3", "4")])
        with self.assertRaises(XpsLatchStateError):
            self.latch.read_rows(0, 5)
        partial = self.latch.read_rows(0, 5, allow_partial=True)
        self.assertTrue(partial.truncated)
        self.assertFalse(partial.complete)
        self.assertEqual(partial.row_indices, (0, 1))
        self.assertEqual([issue.kind for issue in partial.issues], ["shortfall"])

    def test_read_rows_flags_bad_line_and_transport_error_without_padding(self) -> None:
        self.configure_and_start(3)
        self.mock.inject_triggers([("1.0", "2.0"), ("3.0", "4.0"), ("5.0", "6.0")])
        self.mock.corrupt_row(1, "1.5")  # 缺列
        self.mock.fail_data_row(2, -17, "index out of range")
        result = self.latch.read_rows(0, 3)
        self.assertFalse(result.complete)
        self.assertEqual(result.row_indices, (0,))
        self.assertEqual(
            [issue.kind for issue in result.issues],
            ["wrong_column_count", "transport_error"],
        )
        self.assertEqual(result.issues[0].raw_line, "1.5")
        self.assertEqual(result.issues[1].code, -17)
        # 没有用 NaN/0/邻近值填充
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0].raw_x, "1.0")

    def test_batch_read_aborts_after_consecutive_transport_errors(self) -> None:
        self.mock = MockXpsTransport(positioners=POS)
        self.latch = XpsExternalLatch(
            self.mock, POS, max_consecutive_read_errors=2
        )
        self.latch.configure(4)
        self.latch.start()
        self.mock.inject_triggers([("1", "1"), ("2", "2"), ("3", "3"), ("4", "4")])
        self.mock.fail_data_row(0, -1, "connection lost")
        self.mock.fail_data_row(1, -1, "connection lost")
        result = self.latch.read_rows(0, 4)
        self.assertTrue(result.truncated)
        self.assertFalse(result.complete)
        self.assertEqual(result.row_indices, ())
        kinds = [issue.kind for issue in result.issues]
        self.assertIn("transport_error", kinds)
        self.assertIn("batch_aborted", kinds)
        self.assertEqual(result.rows, ())

    def test_wait_timeout_reports_current_and_keeps_data(self) -> None:
        clock = FakeClock(step=0.02)
        self.mock = MockXpsTransport(positioners=POS)
        self.latch = XpsExternalLatch(
            self.mock, POS, clock=clock, sleep=clock.sleep, poll_interval_s=0.01
        )
        self.latch.configure(2)
        self.latch.start()
        with self.assertRaises(XpsLatchTimeout) as ctx:
            self.latch.wait_for_count(1, timeout_s=0.05)
        self.assertEqual(ctx.exception.current, 0)
        self.assertEqual(ctx.exception.target, 1)
        # 超时本身不停止采集、不截断；之后通过真实触发完成收尾。
        self.assertTrue(self.mock.external_running)
        self.mock.inject_triggers([("1", "2"), ("3", "4")])
        self.assertEqual(self.latch.wait_for_count(2, timeout_s=0.0).current, 2)
        self.latch.stop_and_save()
        report = self.latch.cleanup()
        self.assertTrue(report.ok, report.to_dict())

    def test_read_rows_on_malformed_values(self) -> None:
        self.configure_and_start(3)
        self.mock.inject_triggers([("1", "2"), ("3", "4"), ("5", "6")])
        self.mock.corrupt_row(0, "nan;2")
        self.mock.corrupt_row(1, "abc;2")
        self.mock.corrupt_row(2, "1;2;3")
        result = self.latch.read_rows(0, 3)
        self.assertEqual(result.rows, ())
        self.assertEqual(
            [issue.kind for issue in result.issues],
            ["non_finite_number", "invalid_number", "wrong_column_count"],
        )


class ConflictAndOwnershipTests(AdapterTestBase):
    def test_inspect_is_read_only(self) -> None:
        mock = MockXpsTransport(positioners=POS)
        latch = XpsExternalLatch(mock, POS)
        cap = latch.inspect()
        names = {name for name, _ in mock.calls}
        writes = {
            "event_extended_configuration_trigger_set",
            "event_extended_configuration_action_set",
            "event_extended_start",
            "event_extended_remove",
            "gathering_external_configuration_set",
            "gathering_external_data_get",
            "gathering_external_stop_and_save",
        }
        self.assertFalse(names & writes, f"inspect 不应写控制器：{names & writes}")
        self.assertTrue(cap.readonly)
        self.assertTrue(cap.can_configure, cap.blockers)
        self.assertEqual(cap.blockers, ())

    def test_existing_different_configuration_blocks_without_overwrite(self) -> None:
        existing = ["Group2.X.ExternalLatchPosition", "GPIO1.ADC1"]
        self.mock.gathering_external_configuration_set(existing)
        before = len(self.mock.calls)
        with self.assertRaises(XpsLatchConflict):
            self.latch.configure(10)
        self.assertEqual(self.mock.configured_types, tuple(existing))
        new_calls = self.mock.calls[before:]
        self.assertFalse(
            any(name == "gathering_external_configuration_set" for name, _ in new_calls)
        )

    def test_active_external_gathering_event_blocks(self) -> None:
        event_id = self.mock.inject_active_event()
        cap = self.latch.inspect()
        self.assertIn(event_id, cap.blocking_event_ids)
        self.assertFalse(cap.can_configure)
        with self.assertRaises(XpsLatchConflict):
            self.latch.configure(10)
        self.assertIsNone(self.mock.configured_types)
        self.assertEqual(self.mock.active_event_ids, (event_id,))

    def test_matching_foreign_configuration_blocks_by_default(self) -> None:
        types = [latch_type_for(p) for p in POS]
        self.mock.gathering_external_configuration_set(types)
        with self.assertRaises(XpsLatchConflict):
            self.latch.configure(10)

        # 显式允许复用时不再重复 Set，但仍保持原配置
        mock = MockXpsTransport(positioners=POS)
        mock.gathering_external_configuration_set(types)
        latch = XpsExternalLatch(mock, POS, allow_reuse_matching_configuration=True)
        before = len(mock.calls)
        latch.configure(10)
        self.assertFalse(
            any(
                name == "gathering_external_configuration_set"
                for name, _ in mock.calls[before:]
            )
        )
        self.assertEqual(latch.state, "configured")
        report = latch.cleanup()
        self.assertTrue(report.ok, report.to_dict())

    def test_start_rechecks_conflict_before_starting(self) -> None:
        self.latch.configure(10)
        event_id = self.mock.inject_active_event()
        with self.assertRaises(XpsLatchConflict):
            self.latch.start()
        self.assertIsNone(self.mock.buffer_action)
        self.assertFalse(
            any(name == "event_extended_start" for name, _ in self.mock.calls)
        )
        self.assertEqual(self.mock.active_event_ids, (event_id,))
        # 未启动，cleanup 不调用 StopAndSave，释放租约
        report = self.latch.cleanup()
        self.assertFalse(report.stop_attempted)
        self.assertFalse(report.gathering_residual_risk)
        self.assertTrue(report.lease_released)

    def test_cleanup_removes_only_own_event(self) -> None:
        self.mock = MockXpsTransport(
            positioners=POS, auto_remove_immediate_events=False
        )
        self.latch = XpsExternalLatch(self.mock, POS)
        other_id = self.mock.inject_active_event(
            trigger=("Always", ("0", "0", "0", "0")),
            action=("GatheringOneData", ("0", "0", "0", "0")),
        )
        self.latch.configure(4)
        own_id = self.latch.start()
        self.assertNotEqual(other_id, own_id)
        self.mock.inject_triggers([("1", "2"), ("3", "4")])
        self.latch.read_rows(0, 2)
        self.latch.stop_and_save()
        report = self.latch.cleanup()
        self.assertTrue(report.ok, report.to_dict())
        self.assertIn(other_id, self.mock.active_event_ids)
        self.assertNotIn(own_id, self.mock.active_event_ids)
        self.assertTrue(report.lease_released)
        self.assertIn(("event_extended_remove", (own_id,)), self.mock.calls)
        self.assertFalse(
            any(
                name == "event_extended_remove" and args == (-1,)
                for name, args in self.mock.calls
            )
        )
        # 清理操作是幂等的
        again = self.latch.cleanup()
        self.assertTrue(again.ok)
        self.assert_no_global_gathering_calls()

    def test_stop_with_zero_rows_reports_residual_and_holds_lease(self) -> None:
        self.latch.configure(2)
        self.latch.start()
        with self.assertRaises(XpsLatchStateError):
            self.latch.stop_and_save()
        report = self.latch.cleanup()
        self.assertTrue(report.gathering_residual_risk)
        self.assertFalse(report.lease_released)
        self.assertNotEqual(self.latch.state, "cleaned")
        self.assertTrue(report.stop_attempted)
        self.assertIn("GatheringStop", " ".join(report.warnings))
        # 残留期间不释放租约，同进程第二个实例不能抢占
        other = XpsExternalLatch(self.mock, POS)
        with self.assertRaises(XpsLatchConflict):
            other.configure(2)
        # 未调用会停掉内部 Gathering 的全局命令
        self.assert_no_global_gathering_calls()

    def test_controller_errors_are_reported_with_codes(self) -> None:
        self.mock.inject_error(
            "gathering_external_configuration_set", -32, "configuration rejected"
        )
        with self.assertRaises(XpsLatchError) as ctx:
            self.latch.configure(10)
        self.assertEqual(ctx.exception.code, -32)
        self.assertEqual(self.latch.state, "new")
        self.assertFalse(
            any(name == "event_extended_start" for name, _ in self.mock.calls)
        )

        mock = MockXpsTransport(positioners=POS)
        latch = XpsExternalLatch(mock, POS)
        latch.configure(10)
        mock.inject_error("event_extended_start", -82, "event buffer full")
        with self.assertRaises(XpsLatchConflict) as ctx2:
            latch.start()
        self.assertEqual(ctx2.exception.code, -82)
        report = latch.cleanup()
        self.assertFalse(report.stop_attempted)
        self.assertTrue(report.lease_released)

    def test_pre_existing_data_requires_explicit_overwrite_for_owned_config(self) -> None:
        # 第一次采集只读掉数据并存盘，cleanup 后缓冲数据仍保留（Mock 的保守建模）
        self.latch.configure(3)
        self.latch.start()
        self.mock.inject_triggers([("1", "2"), ("3", "4"), ("5", "6")])
        self.latch.read_rows(0, 3)
        self.latch.stop_and_save()
        first = self.latch.cleanup()
        self.assertTrue(first.ok)
        # 同一实例已明确读到/保存了旧数据，才允许显式覆盖
        with self.assertRaises(XpsLatchConflict):
            XpsExternalLatch(self.mock, POS).configure(3)
        self.latch.configure(3, allow_overwrite_existing_data=True)
        self.assertEqual(self.latch.state, "configured")
        report = self.latch.cleanup()
        self.assertTrue(report.ok)


class SemanticsTests(AdapterTestBase):
    def test_no_timestamp_and_no_pairing_fields(self) -> None:
        self.assertFalse(LATCH_ROWS_HAVE_TIMESTAMP)
        row_fields = {"index", "raw_line", "raw_x", "raw_y", "x", "y"}
        self.assertEqual({f.name for f in dataclasses.fields(XpsLatchRow)}, row_fields)
        self.assertNotIn("timestamp", {f.name for f in dataclasses.fields(XpsLatchRow)})
        self.assertFalse(hasattr(XpsLatchRow, "timestamp"))

        self.configure_and_start(1)
        self.mock.inject_triggers([("1.0", "2.0")])
        result = self.latch.read_rows(0, 1)
        self.assertTrue(result.complete)
        payload = result.to_dict()
        self.assertFalse(payload["coordinate_semantics"]["has_timestamp"])
        self.assertEqual(payload["coordinate_semantics"]["pairing"], "none")
        self.assertEqual(payload["coordinate_semantics"]["edge_state"], "unknown")
        self.assertFalse(payload["rows"][0]["has_timestamp"])
        self.assertEqual(payload["rows"][0]["edge_state"], "unknown")
        self.latch.stop_and_save()
        self.latch.cleanup()

    def test_coordinate_calibration_explicit_units_direction_and_zero(self) -> None:
        row = XpsLatchRow(
            index=0,
            raw_line="1.5;-2.5",
            raw_x="1.5",
            raw_y="-2.5",
            x=1.5,
            y=-2.5,
        )
        unknown = XpsLatchAxisCalibration(
            positioner=POS[0], raw_units="unknown", user_unit="mm"
        )
        self.assertFalse(unknown.valid)
        self.assertIn("scale is missing", " ".join(unknown.issues))
        value, reasons = unknown.convert(1.5)
        self.assertIsNone(value)
        self.assertTrue(reasons)

        x_cal = XpsLatchAxisCalibration(
            positioner=POS[0],
            raw_units="count",
            user_unit="mm",
            scale=0.0005,
            zero_raw=0.5,
            direction=-1,
            source="synthetic-calibration",
        )
        y_cal = XpsLatchAxisCalibration(
            positioner=POS[1],
            raw_units="count",
            user_unit="mm",
            scale=0.001,
            zero_raw=0.0,
            direction=1,
            source="synthetic-calibration",
        )
        coords = convert_latch_row(row, x_cal, y_cal)
        self.assertTrue(coords.valid)
        self.assertAlmostEqual(coords.x, (1.5 - 0.5) * 0.0005 * -1)
        self.assertAlmostEqual(coords.y, -2.5 * 0.001)
        self.assertEqual(coords.x_unit, "mm")
        self.assertEqual(coords.y_unit, "mm")
        self.assertFalse(coords.has_timestamp)

        # 缺一个轴的方向/零点时整体无效，原始值仍在
        bad_y = XpsLatchAxisCalibration(
            positioner=POS[1], raw_units="count", user_unit="mm", scale=0.001
        )
        bad = convert_latch_row(row, x_cal, bad_y)
        self.assertFalse(bad.valid)
        self.assertIsNone(bad.y)
        self.assertIsNone(bad.y_unit)
        self.assertEqual(bad.raw_y, "-2.5")
        self.assertIsNotNone(bad.x)

        # 轴与 positioner 绑定，不能把 Y 标定误用于 X
        with self.assertRaises(ValueError):
            self.latch.convert_row(row, y_cal, x_cal)

    def test_read_results_are_not_converted_to_mm(self) -> None:
        self.configure_and_start(1)
        self.mock.inject_triggers([("123.5", "-456.5")])
        result = self.latch.read_rows(0, 1)
        self.assertTrue(result.complete)
        self.assertEqual(result.rows[0].x, 123.5)
        self.assertEqual(result.rows[0].raw_x, "123.5")
        self.assertTrue(self.latch.convert_row(
            result.rows[0],
            XpsLatchAxisCalibration(POS[0], "count", "mm", 0.0005, 0.0, 1),
            XpsLatchAxisCalibration(POS[1], "count", "mm", 0.0005, 0.0, 1),
        ).valid)
        self.latch.stop_and_save()
        self.latch.cleanup()


class DriverTransportTests(unittest.TestCase):
    def test_newportxps_return_layouts_are_normalized(self) -> None:
        class FakeDriver:
            def __init__(self) -> None:
                self.calls = []

            def EventExtendedStart(self, socket_id):
                self.calls.append(("EventExtendedStart", socket_id))
                return [0, 7]  # newportxps 低层返回 [error_code, event_id]

            def GatheringExternalCurrentNumberGet(self, socket_id):
                return [0, 3, 10]

            def PositionerHardInterpolatorFactorGet(self, socket_id, positioner):
                return [0, 65536]

            def GatheringExternalDataGet(self, socket_id, index):
                return (0, "1.0;2.0")

            def GatheringExternalConfigurationSet(self, socket_id, types):
                self.config_types = list(types)
                return (0, "")

            def EventExtendedConfigurationTriggerSet(
                self, socket_id, names, p1, p2, p3, p4
            ):
                self.trigger_set = (list(names), list(p1), list(p2), list(p3), list(p4))
                return (0, "")

            def EventExtendedConfigurationActionSet(
                self, socket_id, names, p1, p2, p3, p4
            ):
                self.action_set = (list(names), list(p1), list(p2), list(p3), list(p4))
                return (0, "")

            def FirmwareVersionGet(self, socket_id):
                return (0, "3.9.0")

            def GatheringExternalConfigurationGet(self, socket_id):
                raise RuntimeError("socket lost")

        driver = FakeDriver()
        transport = XpsDriverTransport(driver, 5)
        self.assertEqual(transport.event_extended_start(), (0, 7))
        self.assertEqual(transport.gathering_external_current_number_get(), (0, (3, 10)))
        self.assertEqual(
            transport.positioner_hard_interpolator_factor_get("Group2.X"),
            (0, 65536),
        )
        self.assertEqual(transport.gathering_external_data_get(0), (0, "1.0;2.0"))
        self.assertEqual(transport.firmware_version_get(), (0, "3.9.0"))
        transport.gathering_external_configuration_set(["A", "B"])
        self.assertEqual(driver.config_types, ["A", "B"])
        transport.event_extended_configuration_trigger_set(
            [("Immediate", ("0", "0", "0", "0"))]
        )
        self.assertEqual(driver.trigger_set[0], ["Immediate"])
        self.assertEqual(driver.trigger_set[1], ["0"])
        transport.event_extended_configuration_action_set(
            [("ExternalGatheringRun", ("10", "1", "0", "0"))]
        )
        self.assertEqual(driver.action_set[0], ["ExternalGatheringRun"])
        self.assertEqual(driver.action_set[2], ["1"])
        # 驱动异常不能伪装成成功
        err, payload = transport.gathering_external_configuration_get()
        self.assertNotEqual(err, 0)
        self.assertIn("socket lost", str(payload))
        self.assertEqual(driver.calls[0], ("EventExtendedStart", 5))


if __name__ == "__main__":
    unittest.main(verbosity=2)
