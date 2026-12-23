"""XPS 外部锁存的离线 Mock 传输实现。

只模拟 ``GatheringExternal*`` / ``EventExtended*`` 的有限语义，用于单元
测试与离线回放；不连接网络、不导入任何厂商 SDK 或相机库。

刻意只实现本适配层允许的接口，不提供 GatheringStop /
GatheringStopAndSave / GatheringReset / 运动 / GPIO 配置，这样测试可以
断言适配层绝不会调用“顺带停掉内部 Gathering”的命令。
"""

from __future__ import annotations

from typing import Any, Sequence

from .xps_latch import (
    EXTERNAL_GATHERING_ACTION,
    EXTERNAL_GATHERING_DIVISOR,
    LATCH_TYPE_SUFFIX,
    MAX_EXTERNAL_GATHERING_POINTS,
    MAX_EXTERNAL_GATHERING_TYPES,
)


class MockXpsTransport:
    """可注入故障、事件、触发和数据行的 XPS 外部采集 Mock。

    错误队列 ``inject_error`` 按方法名先进先出；数据行可用
    ``corrupt_row`` / ``fail_data_row`` 模拟异常。所有接口调用都记录在
    ``calls``，用于断言只清理自身资源。
    """

    def __init__(
        self,
        *,
        positioners: Sequence[str] = ("Group1.X", "Group1.Y"),
        firmware_version: str = "MOCK-XPS-D",
        external_types: Sequence[str] | None = None,
        interpolator_factor: int = 65536,
        auto_remove_immediate_events: bool = True,
        retain_buffer_after_save: bool = True,
    ) -> None:
        self.positioners = tuple(positioners)
        self.firmware_version = firmware_version
        if external_types is None:
            external_types = tuple(
                f"{p}{LATCH_TYPE_SUFFIX}" for p in self.positioners
            ) + ("GPIO1.ADC1",)
        self.external_types = tuple(external_types)
        self.interpolator_factor = interpolator_factor
        self.auto_remove_immediate_events = auto_remove_immediate_events
        self.retain_buffer_after_save = retain_buffer_after_save

        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._error_queue: dict[str, list[tuple[int, str]]] = {}

        self._config: list[str] | None = None
        self._buffer_trigger: tuple[str, tuple[str, str, str, str]] | None = None
        self._buffer_action: tuple[str, tuple[str, str, str, str]] | None = None
        self._max_points = 0
        self._divisor = EXTERNAL_GATHERING_DIVISOR
        self._rows: list[str] = []
        self._running = False
        self._saved = False
        self._auto_completed = False
        self._trigger_count = 0
        self._event_seq = 0
        self._active_events: dict[int, dict[str, Any]] = {}
        self._saved_rows: list[str] | None = None
        self._saved_log: list[str] = []

        self._row_overrides: dict[int, str] = {}
        self._row_errors: dict[int, tuple[int, str]] = {}

    # ------------------------------------------------------------------
    # 测试辅助（不属于 XPS 协议）
    # ------------------------------------------------------------------
    def _record(self, method: str, *args: Any) -> None:
        self.calls.append((method, tuple(args)))

    def _maybe_fail(self, method: str) -> tuple[int, str] | None:
        queue = self._error_queue.get(method)
        if queue:
            return queue.pop(0)
        return None

    def inject_error(
        self, method: str, code: int, message: str = "injected mock error", *, times: int = 1
    ) -> None:
        """让下一次（或 times 次）该方法返回指定错误码。"""
        if times < 1:
            raise ValueError("times 必须 >=1")
        self._error_queue.setdefault(method, []).extend([(int(code), message)] * times)

    def corrupt_row(self, index: int, raw_line: str) -> None:
        """让索引处的 DataGet 返回指定原始行（用于坏行/缺列测试）。"""
        self._row_overrides[int(index)] = raw_line

    def fail_data_row(self, index: int, code: int, message: str = "injected row error") -> None:
        self._row_errors[int(index)] = (int(code), message)

    def inject_trigger(self, x: Any, y: Any) -> bool:
        """模拟一个 Sync Input 1 触发；返回是否真的新增了一行。"""
        if not self._running or self._config is None or self._max_points <= 0:
            return False
        self._trigger_count += 1
        divisor = self._divisor if self._divisor > 0 else 1
        if divisor > 1 and self._trigger_count % divisor != 0:
            return False
        if len(self._rows) >= self._max_points:
            self._running = False
            self._auto_completed = True
            return False
        self._rows.append(f"{x};{y}")
        if len(self._rows) >= self._max_points:
            # ExternalGatheringRun 在达到 NbPoints 后自动停止。
            self._running = False
            self._auto_completed = True
        return True

    def inject_triggers(self, pairs: Sequence[tuple[Any, Any]]) -> int:
        return sum(1 for x, y in pairs if self.inject_trigger(x, y))

    def inject_active_event(
        self,
        *,
        trigger: tuple[str, tuple[str, str, str, str]] = (
            "Always",
            ("0", "0", "0", "0"),
        ),
        action: tuple[str, tuple[str, str, str, str]] = (
            EXTERNAL_GATHERING_ACTION,
            ("100", "1", "0", "0"),
        ),
    ) -> int:
        """插入一个由其他会话占用的事件（用于冲突测试）。"""
        event_id = self._allocate_event_id()
        if event_id is None:
            return -82
        self._active_events[event_id] = {
            "trigger": trigger,
            "action": action,
            "permanent": trigger[0] in {"Always", "Timer"},
        }
        return event_id

    def force_abort(self) -> None:
        """测试收尾：直接丢弃模拟采集，不经过任何 XPS API。"""
        self._running = False
        self._rows.clear()
        self._saved = False
        self._auto_completed = False
        self._max_points = 0

    def _allocate_event_id(self) -> int | None:
        for event_id in range(50):
            if event_id not in self._active_events:
                return event_id
        return None

    def _format_event(self, trigger: tuple[str, tuple[str, ...]], action: tuple[str, tuple[str, ...]]) -> str:
        def fmt(pair: tuple[str, tuple[str, ...]]) -> str:
            name, params = pair
            return ",".join((name, *[str(p) for p in params]))

        return f"{fmt(trigger)};{fmt(action)}"

    # 属性（测试观察）
    @property
    def configured_types(self) -> tuple[str, ...] | None:
        return tuple(self._config) if self._config is not None else None

    @property
    def row_count(self) -> int:
        return len(self._rows)

    @property
    def external_running(self) -> bool:
        return self._running

    @property
    def saved(self) -> bool:
        return self._saved

    @property
    def auto_completed(self) -> bool:
        return self._auto_completed

    @property
    def saved_rows(self) -> tuple[str, ...] | None:
        return tuple(self._saved_rows) if self._saved_rows is not None else None

    @property
    def active_event_ids(self) -> tuple[int, ...]:
        return tuple(sorted(self._active_events))

    @property
    def buffer_trigger(self) -> tuple[str, tuple[str, str, str, str]] | None:
        return self._buffer_trigger

    @property
    def buffer_action(self) -> tuple[str, tuple[str, str, str, str]] | None:
        return self._buffer_action

    # ------------------------------------------------------------------
    # XpsLatchTransport 实现
    # ------------------------------------------------------------------
    def event_extended_configuration_trigger_set(
        self, events: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]:
        self._record("event_extended_configuration_trigger_set", list(events))
        failure = self._maybe_fail("event_extended_configuration_trigger_set")
        if failure:
            return failure
        if not events:
            return -17, "no events"
        name, params = events[0]
        if len(params) != 4:
            return -17, "trigger needs 4 parameters"
        self._buffer_trigger = (str(name), tuple(str(p) for p in params))
        return 0, ""

    def event_extended_configuration_action_set(
        self, actions: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]:
        self._record("event_extended_configuration_action_set", list(actions))
        failure = self._maybe_fail("event_extended_configuration_action_set")
        if failure:
            return failure
        if not actions:
            return -17, "no actions"
        name, params = actions[0]
        if len(params) != 4:
            return -17, "action needs 4 parameters"
        name = str(name)
        params = tuple(str(p) for p in params)
        if name == EXTERNAL_GATHERING_ACTION:
            if self._config is None:
                return -32, "external gathering is not configured"
            try:
                points = int(params[0])
                divisor = int(params[1])
            except ValueError:
                return -17, "invalid NbPoints/Divisor"
            if points < 1 or divisor < 1:
                return -17, "NbPoints and Divisor must be >=1"
            if points * len(self._config) > MAX_EXTERNAL_GATHERING_POINTS:
                return -17, "NbPoints * data types exceeds 1,000,000"
        self._buffer_action = (name, params)
        return 0, ""

    def event_extended_start(self) -> tuple[int, Any]:
        self._record("event_extended_start")
        failure = self._maybe_fail("event_extended_start")
        if failure:
            return failure
        if self._buffer_trigger is None:
            return -80, "event not configured"
        if self._buffer_action is None:
            return -81, "action not configured"
        event_id = self._allocate_event_id()
        if event_id is None:
            return -82, "event buffer is full"
        name, params = self._buffer_action
        if name == EXTERNAL_GATHERING_ACTION:
            if self._config is None:
                return -32, "external gathering is not configured"
            try:
                points = int(params[0])
                divisor = int(params[1])
            except ValueError:
                return -17, "invalid NbPoints/Divisor"
            if points < 1 or divisor < 1:
                return -17, "NbPoints and Divisor must be >=1"
            if points * len(self._config) > MAX_EXTERNAL_GATHERING_POINTS:
                return -17, "NbPoints * data types exceeds 1,000,000"
            self._max_points = points
            self._divisor = divisor
            self._trigger_count = 0
            self._rows = []
            self._row_overrides.clear()
            self._row_errors.clear()
            self._running = True
            self._saved = False
            self._auto_completed = False
            self._saved_rows = None
        self._active_events[event_id] = {
            "trigger": self._buffer_trigger,
            "action": self._buffer_action,
            "permanent": self._buffer_trigger[0] in {"Always", "Timer"},
        }
        # Immediate 是一次性事件：动作被触发后事件从调度器自动删除。
        if (
            self.auto_remove_immediate_events
            and self._buffer_trigger[0] == "Immediate"
        ):
            self._active_events.pop(event_id, None)
        return 0, event_id

    def event_extended_all_get(self) -> tuple[int, Any]:
        self._record("event_extended_all_get")
        failure = self._maybe_fail("event_extended_all_get")
        if failure:
            return failure
        ids = sorted(self._active_events)
        if not ids:
            return -83, "event ID not defined"
        return 0, ",".join(str(i) for i in ids)

    def event_extended_get(self, event_id: int) -> tuple[int, Any]:
        self._record("event_extended_get", int(event_id))
        failure = self._maybe_fail("event_extended_get")
        if failure:
            return failure
        event = self._active_events.get(int(event_id))
        if event is None:
            return -83, "event ID not defined"
        return 0, self._format_event(event["trigger"], event["action"])

    def event_extended_remove(self, event_id: int) -> tuple[int, Any]:
        self._record("event_extended_remove", int(event_id))
        failure = self._maybe_fail("event_extended_remove")
        if failure:
            return failure
        event_id = int(event_id)
        if event_id == -1:
            self._active_events.clear()
            return 0, ""
        if not (0 <= event_id <= 49):
            return -17, "event ID out of range"
        if event_id not in self._active_events:
            return -83, "event ID not defined"
        del self._active_events[event_id]
        return 0, ""

    def event_extended_configuration_trigger_get(self) -> tuple[int, Any]:
        self._record("event_extended_configuration_trigger_get")
        failure = self._maybe_fail("event_extended_configuration_trigger_get")
        if failure:
            return failure
        if self._buffer_trigger is None:
            return -80, "event not configured"
        return 0, ",".join((self._buffer_trigger[0], *self._buffer_trigger[1]))

    def event_extended_configuration_action_get(self) -> tuple[int, Any]:
        self._record("event_extended_configuration_action_get")
        failure = self._maybe_fail("event_extended_configuration_action_get")
        if failure:
            return failure
        if self._buffer_action is None:
            return -81, "action not configured"
        return 0, ",".join((self._buffer_action[0], *self._buffer_action[1]))

    def gathering_external_list_get(self) -> tuple[int, Any]:
        self._record("gathering_external_list_get")
        failure = self._maybe_fail("gathering_external_list_get")
        if failure:
            return failure
        return 0, ";".join(self.external_types)

    def gathering_external_configuration_set(
        self, types: Sequence[str]
    ) -> tuple[int, Any]:
        self._record("gathering_external_configuration_set", list(types))
        failure = self._maybe_fail("gathering_external_configuration_set")
        if failure:
            return failure
        types = [str(t) for t in types]
        if self._running:
            return -43, "gathering running"
        if not types:
            return -17, "empty type list"
        if len(types) > MAX_EXTERNAL_GATHERING_TYPES:
            return -17, "too many data types"
        unknown = [t for t in types if t not in self.external_types]
        if unknown:
            return -29, f"unknown gathering type: {unknown[0]}"
        self._config = types
        self._max_points = 0
        self._divisor = EXTERNAL_GATHERING_DIVISOR
        self._rows = []
        self._running = False
        self._saved = False
        self._auto_completed = False
        self._saved_rows = None
        self._row_overrides.clear()
        self._row_errors.clear()
        self._trigger_count = 0
        return 0, ""

    def gathering_external_configuration_get(self) -> tuple[int, Any]:
        self._record("gathering_external_configuration_get")
        failure = self._maybe_fail("gathering_external_configuration_get")
        if failure:
            return failure
        if self._config is None:
            return -32, "gathering not configured"
        return 0, ";".join(self._config)

    def gathering_external_current_number_get(self) -> tuple[int, Any]:
        self._record("gathering_external_current_number_get")
        failure = self._maybe_fail("gathering_external_current_number_get")
        if failure:
            return failure
        if self._config is None:
            return -32, "gathering not configured"
        return 0, (len(self._rows), self._max_points)

    def gathering_external_data_get(self, index: int) -> tuple[int, Any]:
        self._record("gathering_external_data_get", int(index))
        failure = self._maybe_fail("gathering_external_data_get")
        if failure:
            return failure
        if self._config is None:
            return -32, "gathering not configured"
        index = int(index)
        if index < 0 or index >= len(self._rows):
            return -17, "index out of range"
        if index in self._row_errors:
            return self._row_errors[index]
        if index in self._row_overrides:
            return 0, self._row_overrides[index]
        return 0, self._rows[index]

    def gathering_external_stop_and_save(self) -> tuple[int, Any]:
        self._record("gathering_external_stop_and_save")
        failure = self._maybe_fail("gathering_external_stop_and_save")
        if failure:
            return failure
        if self._config is None:
            return -32, "gathering not configured"
        if not self._rows:
            # 手册：GatheringExternalStopAndSave 检查数据数 >0(-30)。
            return -30, "no data to save"
        self._running = False
        self._saved = True
        self._saved_rows = list(self._rows)
        if not self.retain_buffer_after_save:
            self._rows.clear()
        return 0, ""

    def positioner_hard_interpolator_factor_get(self, positioner: str) -> tuple[int, Any]:
        self._record("positioner_hard_interpolator_factor_get", str(positioner))
        failure = self._maybe_fail("positioner_hard_interpolator_factor_get")
        if failure:
            return failure
        if positioner not in self.positioners:
            return -8, "wrong object type (mock only knows configured positioners)"
        return 0, self.interpolator_factor

    def firmware_version_get(self) -> tuple[int, Any]:
        self._record("firmware_version_get")
        failure = self._maybe_fail("firmware_version_get")
        if failure:
            return failure
        return 0, self.firmware_version
