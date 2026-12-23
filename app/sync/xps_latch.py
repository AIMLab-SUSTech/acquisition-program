"""XPS-D 外部锁存适配层（离线优先，只做外部锁存，不接管内部 Gathering）。

设计边界
--------
* 只包装 XPS-D 的 ExternalGathering* / EventExtended* 接口；不连接控制器，
  不调用任何运动、回零、GPIO 配置、相机或内部 Gathering 的开始/停止命令。
* 使用两列 ``<Group>.<Positioner>.ExternalLatchPosition``，动作固定为
  ``ExternalGatheringRun(N, 1, 0, 0)``，触发固定为一次性 ``Immediate`` 事件。
* ``Divisor`` 固定为 1，不做自动改分频。
* 只读检查接口不写控制器；``inspect()`` 只调用 Get 类函数。
* 不假设锁存行带时间戳，也不把读出的原始点当成已经与相机帧有效配对。
* 清理时只删除本实例创建的 EventExtended 事件；不调用会同时停掉内部
  Gathering 的 ``GatheringStop`` / ``GatheringStopAndSave``，也不调用
  ``GatheringReset``。
* ``GatheringExternalStopAndSave`` 只用在本实例已启动过的外部采集上。
  手册明确禁止在运动（含回零）过程中调用 StopAndSave 系列函数，调用方
  必须自己保证已停采、运动已结束。

API 依据见同目录 README.md；关键手册出处：
* XPS-D Features Manual EDH0407En1052 §7.2、§8.4；
* XPS Unified Programmer's Manual EDH0373En1045（GatheringExternal*、
  EventExtended*、PositionerHardInterpolatorFactorGet 条目）。
"""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

# ---------------------------------------------------------------------------
# 常量（全部来自手册；真实固件回读值仍应在现场核对）
# ---------------------------------------------------------------------------
LATCH_TYPE_SUFFIX = ".ExternalLatchPosition"
EXTERNAL_GATHERING_ACTION = "ExternalGatheringRun"
EXTERNAL_GATHERING_DIVISOR = 1
IMMEDIATE_EVENT = "Immediate"
MAX_EXTERNAL_GATHERING_POINTS = 1_000_000
MAX_EXTERNAL_GATHERING_TYPES = 25
EVENT_ID_MIN = 0
EVENT_ID_MAX = 49

#: 锁存数据行没有控制器时间戳。此处显式声明，避免下游把行号当时间。
LATCH_ROWS_HAVE_TIMESTAMP = False

#: 坐标语义的固定说明，导出 CSV/JSON 时原样携带，便于下游判断。
COORDINATE_NOTE = (
    "ExternalLatchPosition 返回的是未作位置误差校正的编码器位置"
    "（uncorrected encoder position），不是用户标定的 mm 坐标，也不是"
    "原始计数或时间戳。RS422 编码器的位置分辨率等于编码器分辨率；"
    "1 Vpp 正余弦编码器为标尺节距除以硬插补系数（XPS-D 通常固定为 65536，"
    "应由 PositionerHardInterpolatorFactorGet 现场读取，不能硬编码）。"
    "返回值的单位、方向、零点和轴零点需逐轴用现场标定确认；变换必须显式"
    "提供 scale、zero_raw、direction、raw_units、user_unit，不能默认 mm。"
)

#: 只能在停采且运动结束后调用的 API，禁止在运动中调用。
STOP_AND_SAVE_WARNING = (
    "GatheringExternalStopAndSave 必须在所有运动/回零完成后调用；"
    "手册禁止在运动序列中访问控制器闪存或调用 StopAndSave 系列函数。"
)

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class XpsLatchError(RuntimeError):
    """XPS 外部锁存适配层错误基类。"""

    def __init__(
        self,
        message: str,
        *,
        operation: str | None = None,
        code: int | None = None,
        detail: str | None = None,
    ) -> None:
        self.operation = operation
        self.code = code
        self.detail = detail
        self.message = message
        prefix = f"{operation}: " if operation else ""
        suffix = f" (error={code})" if code is not None else ""
        extra = f" [{detail}]" if detail else ""
        super().__init__(f"{prefix}{message}{suffix}{extra}")


class XpsLatchConflict(XpsLatchError):
    """已有其他会话/事件占用了外部采集或事件槽。"""


class XpsLatchTimeout(XpsLatchError):
    """等待触发计数超时；不会自动截断、补齐或假定完成。"""

    def __init__(
        self,
        message: str,
        *,
        current: int | None = None,
        target: int | None = None,
        elapsed_s: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(message, **kwargs)
        self.current = current
        self.target = target
        self.elapsed_s = elapsed_s


class XpsLatchStateError(XpsLatchError):
    """调用顺序、状态或资源归属不符合要求。"""


class XpsLatchProtocolError(XpsLatchError):
    """回读、行格式或传输返回与手册约定不一致。"""


class XpsLatchCapacityError(XpsLatchError):
    """请求点数超过外部采集容量。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class XpsLatchCount:
    current: int
    maximum: int

    def to_dict(self) -> dict[str, int]:
        return {"current": self.current, "maximum": self.maximum}


@dataclass(frozen=True)
class XpsLatchRow:
    """外部锁存缓冲的一行（两轴），无时间戳、无配对信息。

    ``raw_x`` / ``raw_y`` 是控制器返回的原始十进制字符串，保留用于追溯；
    ``x`` / ``y`` 只是原始字符串的 float 解析结果，仍处于控制器的未校正
    编码器坐标，不是 mm，也未应用任何标定。
    """

    index: int
    raw_line: str
    raw_x: str
    raw_y: str
    x: float
    y: float

    has_timestamp = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "raw_line": self.raw_line,
            "raw_x": self.raw_x,
            "raw_y": self.raw_y,
            "x": self.x,
            "y": self.y,
            "has_timestamp": False,
            "edge_state": "unknown",
        }


@dataclass(frozen=True)
class XpsLatchReadIssue:
    index: int | None
    kind: str
    message: str
    raw_line: str | None = None
    code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "message": self.message,
            "raw_line": self.raw_line,
            "code": self.code,
        }


@dataclass(frozen=True)
class XpsLatchReadResult:
    start_index: int
    requested: int
    count_at_start: int
    rows: tuple[XpsLatchRow, ...]
    issues: tuple[XpsLatchReadIssue, ...] = ()
    truncated: bool = False

    @property
    def complete(self) -> bool:
        """请求的每个下标都读到且格式有效，且未被截断。"""
        return (
            not self.truncated
            and not self.issues
            and len(self.rows) == self.requested
        )

    @property
    def row_indices(self) -> tuple[int, ...]:
        """已成功解析进入 rows 的下标；失败行只出现在 issues 里。"""
        return tuple(row.index for row in self.rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_index": self.start_index,
            "requested": self.requested,
            "count_at_start": self.count_at_start,
            "complete": self.complete,
            "truncated": self.truncated,
            "rows": [row.to_dict() for row in self.rows],
            "issues": [issue.to_dict() for issue in self.issues],
            "coordinate_semantics": {
                "source": "xps_external_latch",
                "data_type_suffix": LATCH_TYPE_SUFFIX,
                "has_timestamp": False,
                "edge_state": "unknown",
                "pairing": "none",
                "note": COORDINATE_NOTE,
            },
        }


@dataclass(frozen=True)
class XpsLatchStopResult:
    stopped: bool
    saved: bool
    already_stopped: bool

    def to_dict(self) -> dict[str, bool]:
        return {
            "stopped": self.stopped,
            "saved": self.saved,
            "already_stopped": self.already_stopped,
        }


@dataclass(frozen=True)
class XpsLatchCleanupReport:
    event_id: int | None
    event_remove_attempted: bool
    event_removed: bool
    event_already_absent: bool
    stop_attempted: bool
    stopped: bool
    stop_error: str | None
    gathering_residual_risk: bool
    configuration_still_configured: bool | None
    lease_released: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors and not self.gathering_residual_risk

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_remove_attempted": self.event_remove_attempted,
            "event_removed": self.event_removed,
            "event_already_absent": self.event_already_absent,
            "stop_attempted": self.stop_attempted,
            "stopped": self.stopped,
            "stop_error": self.stop_error,
            "gathering_residual_risk": self.gathering_residual_risk,
            "configuration_still_configured": self.configuration_still_configured,
            "lease_released": self.lease_released,
            "lease_note": "仅进程内租约；跨进程/外部程序占用不可能完全检测",
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class XpsLatchCapabilities:
    """``inspect()`` 的只读结果。

    ``blockers`` 非空时，当前状态下不应写入配置或启动事件；调用方应把
    blockers 原样上报，而不是自行忽略。``readonly`` 恒为 True。
    """

    readonly: bool
    positioners: tuple[str, str]
    latch_types: tuple[str, str]
    firmware_version: str | None
    external_type_list: tuple[str, ...] | None
    external_type_list_ok: bool | None
    latch_types_available: tuple[bool | None, bool | None]
    external_configuration_configured: bool | None
    external_configuration: tuple[str, ...] | None
    external_configuration_matches: bool | None
    external_count: XpsLatchCount | None
    active_event_ids: tuple[int, ...]
    blocking_event_ids: tuple[int, ...]
    pending_trigger: str | None
    pending_action: str | None
    interpolator_factors: tuple[int | None, int | None]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def can_configure(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict[str, Any]:
        return {
            "readonly": self.readonly,
            "positioners": list(self.positioners),
            "latch_types": list(self.latch_types),
            "firmware_version": self.firmware_version,
            "external_type_list": (
                list(self.external_type_list)
                if self.external_type_list is not None
                else None
            ),
            "external_type_list_ok": self.external_type_list_ok,
            "latch_types_available": list(self.latch_types_available),
            "external_configuration_configured": self.external_configuration_configured,
            "external_configuration": (
                list(self.external_configuration)
                if self.external_configuration is not None
                else None
            ),
            "external_configuration_matches": self.external_configuration_matches,
            "external_count": (
                self.external_count.to_dict() if self.external_count is not None else None
            ),
            "active_event_ids": list(self.active_event_ids),
            "blocking_event_ids": list(self.blocking_event_ids),
            "pending_trigger": self.pending_trigger,
            "pending_action": self.pending_action,
            "interpolator_factors": list(self.interpolator_factors),
            "can_configure": self.can_configure,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "coordinate_note": COORDINATE_NOTE,
        }


# ---------------------------------------------------------------------------
# 坐标标定（显式、逐轴；默认不转换）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class XpsLatchAxisCalibration:
    """单轴从原始编码器坐标到用户坐标的显式标定。

    公式（仅在全部参数有效时使用）::

        user_value = (raw_value - zero_raw) * scale * direction

    * ``scale``：每 1 个控制器原始单位对应的用户单位数，必须 > 0；
    * ``zero_raw``：用户零点对应的原始坐标；
    * ``direction``：只取 +1 或 -1；
    * ``raw_units`` 必须写明。未确认时不要构造“有效”标定，保留原始值并
      注明未知原因。
    """

    positioner: str
    raw_units: str
    user_unit: str
    scale: float | None = None
    zero_raw: float | None = None
    direction: int | None = None
    source: str = "unverified"
    notes: str = ""

    @property
    def issues(self) -> tuple[str, ...]:
        problems: list[str] = []
        if not self.positioner:
            problems.append("missing positioner name")
        if not self.raw_units or self.raw_units.strip().lower() in {"unknown", "?", "none"}:
            problems.append("raw unit is unknown; read it back / calibrate first")
        if not self.user_unit or self.user_unit.strip().lower() in {"unknown", "?", "none"}:
            problems.append("user unit is unknown")
        if self.scale is None:
            problems.append("scale is missing")
        elif not isinstance(self.scale, (int, float)) or not math.isfinite(self.scale) or self.scale <= 0:
            problems.append("scale must be finite and > 0")
        if self.zero_raw is None:
            problems.append("zero_raw is missing")
        elif not isinstance(self.zero_raw, (int, float)) or not math.isfinite(self.zero_raw):
            problems.append("zero_raw must be finite")
        if self.direction not in (-1, 1) or isinstance(self.direction, bool):
            problems.append("direction must be +1 or -1")
        return tuple(problems)

    @property
    def valid(self) -> bool:
        return not self.issues

    def convert(self, raw_value: float) -> tuple[float | None, tuple[str, ...]]:
        problems = list(self.issues)
        if not isinstance(raw_value, (int, float)) or not math.isfinite(raw_value):
            problems.append("raw value is not finite")
        if problems:
            return None, tuple(problems)
        assert self.scale is not None and self.zero_raw is not None and self.direction is not None
        return (float(raw_value) - float(self.zero_raw)) * float(self.scale) * int(self.direction), ()


@dataclass(frozen=True)
class XpsLatchCoordinates:
    """显式标定后的两轴坐标；无效时对应轴为 None，禁止补零。"""

    index: int
    raw_x: str
    raw_y: str
    x: float | None
    y: float | None
    x_unit: str | None
    y_unit: str | None
    valid: bool
    issues: tuple[str, ...] = ()
    has_timestamp = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "raw_x": self.raw_x,
            "raw_y": self.raw_y,
            "x": self.x,
            "y": self.y,
            "x_unit": self.x_unit,
            "y_unit": self.y_unit,
            "valid": self.valid,
            "issues": list(self.issues),
            "has_timestamp": False,
        }


def convert_latch_row(
    row: XpsLatchRow,
    x_calibration: XpsLatchAxisCalibration,
    y_calibration: XpsLatchAxisCalibration,
) -> XpsLatchCoordinates:
    """按显式标定转换一行；任何参数缺失就保留空值并列出原因。"""
    x_value, x_issues = x_calibration.convert(row.x)
    y_value, y_issues = y_calibration.convert(row.y)
    issues = [f"x: {msg}" for msg in x_issues] + [f"y: {msg}" for msg in y_issues]
    valid = not issues
    return XpsLatchCoordinates(
        index=row.index,
        raw_x=row.raw_x,
        raw_y=row.raw_y,
        x=x_value,
        y=y_value,
        x_unit=x_calibration.user_unit if not x_issues else None,
        y_unit=y_calibration.user_unit if not y_issues else None,
        valid=valid,
        issues=tuple(issues),
    )


# ---------------------------------------------------------------------------
# 命名与容量工具
# ---------------------------------------------------------------------------


def validate_positioners(positioners: Sequence[str]) -> tuple[str, str]:
    """校验两个完整 positioner 名（Group.Positioner），返回去空白后的元组。"""
    if isinstance(positioners, (str, bytes)):
        raise ValueError("positioners 必须是两个完整 positioner 名，不能是单个字符串")
    items = tuple(str(p).strip() for p in positioners)
    if len(items) != 2:
        raise ValueError("本适配层固定使用两轴 ExternalLatchPosition，必须恰好提供两个 positioner")
    if items[0] == items[1]:
        raise ValueError("两个锁存轴不能是同一个 positioner")
    for name in items:
        if not name:
            raise ValueError("positioner 名不能为空")
        if name.endswith(LATCH_TYPE_SUFFIX):
            raise ValueError(
                f"{name!r} 是数据类型的完整写法；请传入 positioner 名（Group.Positioner），"
                "本适配层会自动追加 .ExternalLatchPosition"
            )
        if any(ch.isspace() or ch in ",;()" for ch in name):
            raise ValueError(f"非法 positioner 名：{name!r}")
        if "." not in name or name.startswith(".") or name.endswith(".") or ".." in name:
            raise ValueError(f"positioner 需为 Group.Positioner 完整形式：{name!r}")
    return items  # type: ignore[return-value]


def latch_type_for(positioner: str) -> str:
    return f"{positioner}{LATCH_TYPE_SUFFIX}"


def max_points_for_columns(ncols: int) -> int:
    """两列时按手册“点数×列数 < 1,000,000”的保守解释得到 499,999。

    手册另一处写“最大 1,000,000 点 / 列数”，若列数为 2 则正好等于 500,000。
    本适配层按成熟性更高的严格小于解释执行，并在 README 中列为现场待核实项。
    """
    if isinstance(ncols, bool) or not isinstance(ncols, int) or ncols < 1:
        raise ValueError("ncols 必须是正整数")
    if ncols > MAX_EXTERNAL_GATHERING_TYPES:
        raise ValueError("单次外部采集最多 25 个数据类型")
    return (MAX_EXTERNAL_GATHERING_POINTS - 1) // ncols


# ---------------------------------------------------------------------------
# 传输层接口
# ---------------------------------------------------------------------------


class XpsLatchTransport(Protocol):
    """最小外部锁存传输接口。实现不得偷偷执行运动/回零/GPIO 配置。

    所有方法返回 ``(error_code, payload)``。常见约定：
      * 成功时 error_code == 0；
      * 没有配置时 GatheringExternalConfigurationGet 返回 -32；
      * 事件调度器为空时 EventExtendedAllGet 返回 -83；
      * 事件不存在时 EventExtendedGet/Remove 返回 -83；
      * EventExtendedStart 成功时 payload 是 event id（0..49）；
      * CurrentNumberGet 成功时 payload 是 ``(current, maximum)``。
    """

    def event_extended_configuration_trigger_set(
        self, events: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]: ...

    def event_extended_configuration_action_set(
        self, actions: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]: ...

    def event_extended_start(self) -> tuple[int, Any]: ...

    def event_extended_all_get(self) -> tuple[int, Any]: ...

    def event_extended_get(self, event_id: int) -> tuple[int, Any]: ...

    def event_extended_remove(self, event_id: int) -> tuple[int, Any]: ...

    def event_extended_configuration_trigger_get(self) -> tuple[int, Any]: ...

    def event_extended_configuration_action_get(self) -> tuple[int, Any]: ...

    def gathering_external_configuration_set(
        self, types: Sequence[str]
    ) -> tuple[int, Any]: ...

    def gathering_external_configuration_get(self) -> tuple[int, Any]: ...

    def gathering_external_current_number_get(self) -> tuple[int, Any]: ...

    def gathering_external_data_get(self, index: int) -> tuple[int, Any]: ...

    def gathering_external_stop_and_save(self) -> tuple[int, Any]: ...

    def gathering_external_list_get(self) -> tuple[int, Any]: ...

    def positioner_hard_interpolator_factor_get(
        self, positioner: str
    ) -> tuple[int, Any]: ...

    def firmware_version_get(self) -> tuple[int, Any]: ...


class XpsDriverTransport:
    """把 ``newportxps`` 低层 ``XPS_C8_drivers.XPS`` 方法适配为上面的接口。

    只复用调用方已建立的连接；不登录、不连接、不探测设备。构造参数为既有
    driver 对象和 socket id，例如::

        transport = XpsDriverTransport(motion.xps._xps, motion.xps._sid)

    注意 newportxps 2026.1.1 的 ``EventExtendedStart`` 包装器实际返回
    ``[error_code, EventID]``（它自己的示例把它误解包成 eventID, m）。
    这里按“第一项为错误码”统一解析，绝不交换。返回 ``[err, current, max]``
    的 CurrentNumberGet 等函数同样在此归一化。
    """

    def __init__(self, driver: Any, socket_id: int) -> None:
        self.driver = driver
        self.socket_id = int(socket_id)

    def _invoke(self, name: str, *args: Any) -> tuple[int, Any]:
        try:
            method = getattr(self.driver, name)
        except AttributeError:
            return -1, f"driver method missing: {name}"
        try:
            result = method(self.socket_id, *args)
        except Exception as exc:  # 保持统一 (err, payload) 语义
            return -1, f"{name} raised {type(exc).__name__}: {exc}"
        return self._normalize(result)

    @staticmethod
    def _normalize(result: Any) -> tuple[int, Any]:
        if isinstance(result, (list, tuple)):
            items = list(result)
            if not items:
                return -1, "empty driver result"
            try:
                err = int(items[0])
            except (TypeError, ValueError):
                return -1, f"non-integer error code: {items[0]!r}"
            if len(items) == 1:
                return err, None
            if len(items) == 2:
                return err, items[1]
            return err, tuple(items[1:])
        if isinstance(result, int):
            return result, None
        return -1, f"unexpected driver result: {result!r}"

    def event_extended_configuration_trigger_set(
        self, events: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]:
        names = [name for name, _ in events]
        p1 = [params[0] for _, params in events]
        p2 = [params[1] for _, params in events]
        p3 = [params[2] for _, params in events]
        p4 = [params[3] for _, params in events]
        return self._invoke(
            "EventExtendedConfigurationTriggerSet", names, p1, p2, p3, p4
        )

    def event_extended_configuration_action_set(
        self, actions: Sequence[tuple[str, tuple[str, str, str, str]]]
    ) -> tuple[int, Any]:
        names = [name for name, _ in actions]
        p1 = [params[0] for _, params in actions]
        p2 = [params[1] for _, params in actions]
        p3 = [params[2] for _, params in actions]
        p4 = [params[3] for _, params in actions]
        return self._invoke(
            "EventExtendedConfigurationActionSet", names, p1, p2, p3, p4
        )

    def event_extended_start(self) -> tuple[int, Any]:
        return self._invoke("EventExtendedStart")

    def event_extended_all_get(self) -> tuple[int, Any]:
        return self._invoke("EventExtendedAllGet")

    def event_extended_get(self, event_id: int) -> tuple[int, Any]:
        return self._invoke("EventExtendedGet", int(event_id))

    def event_extended_remove(self, event_id: int) -> tuple[int, Any]:
        return self._invoke("EventExtendedRemove", int(event_id))

    def event_extended_configuration_trigger_get(self) -> tuple[int, Any]:
        return self._invoke("EventExtendedConfigurationTriggerGet")

    def event_extended_configuration_action_get(self) -> tuple[int, Any]:
        return self._invoke("EventExtendedConfigurationActionGet")

    def gathering_external_configuration_set(
        self, types: Sequence[str]
    ) -> tuple[int, Any]:
        return self._invoke("GatheringExternalConfigurationSet", list(types))

    def gathering_external_configuration_get(self) -> tuple[int, Any]:
        return self._invoke("GatheringExternalConfigurationGet")

    def gathering_external_current_number_get(self) -> tuple[int, Any]:
        return self._invoke("GatheringExternalCurrentNumberGet")

    def gathering_external_data_get(self, index: int) -> tuple[int, Any]:
        return self._invoke("GatheringExternalDataGet", int(index))

    def gathering_external_stop_and_save(self) -> tuple[int, Any]:
        return self._invoke("GatheringExternalStopAndSave")

    def gathering_external_list_get(self) -> tuple[int, Any]:
        return self._invoke("GatheringExternalListGet")

    def positioner_hard_interpolator_factor_get(
        self, positioner: str
    ) -> tuple[int, Any]:
        return self._invoke(
            "PositionerHardInterpolatorFactorGet", str(positioner)
        )

    def firmware_version_get(self) -> tuple[int, Any]:
        return self._invoke("FirmwareVersionGet")


# ---------------------------------------------------------------------------
# 进程内资源租约（只协调同一进程；跨进程/外部应用仍要靠现场操作纪律）
# ---------------------------------------------------------------------------

_LEASE_LOCK = threading.Lock()
_LEASES: dict[Any, "XpsExternalLatch"] = {}


def _lease_holder(key: Any) -> "XpsExternalLatch | None":
    with _LEASE_LOCK:
        return _LEASES.get(key)


def _acquire_lease(key: Any, owner: "XpsExternalLatch") -> "XpsExternalLatch | None":
    with _LEASE_LOCK:
        holder = _LEASES.get(key)
        if holder is not None and holder is not owner:
            return holder
        _LEASES[key] = owner
        return None


def _release_lease(key: Any, owner: "XpsExternalLatch") -> bool:
    with _LEASE_LOCK:
        if _LEASES.get(key) is owner:
            del _LEASES[key]
            return True
        return False


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class XpsExternalLatch:
    """两轴 XPS-D 硬件外部锁存适配器。

    典型调用顺序（全部必须由调用方在离线/已批准现场编排中驱动）::

        latch = XpsExternalLatch(transport, ("Group1.X", "Group1.Y"))
        latch.configure(nb_points)          # Set 配置并 Get 回读
        latch.start()                       # 配置 Immediate + ExternalGatheringRun(...,1,...)
        latch.wait_for_count(target, timeout_s)
        latch.stop_and_save()               # 停采并保存；仅在停采且运动结束后
        rows = latch.read_rows(0, count=...)  # 或 read_all()
        latch.cleanup()                     # 只删除本实例事件、释放租约

    适配器不会调用 EventExtendedRemove(-1)，不会停止内部 Gathering，也不会
    把读取结果标记为有效帧配对。超时/冲突只抛异常，不自动做“修复”。
    """

    def __init__(
        self,
        transport: XpsLatchTransport,
        positioners: Sequence[str],
        *,
        allow_reuse_matching_configuration: bool = False,
        read_retries: int = 0,
        max_consecutive_read_errors: int = 3,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval_s: float = 0.01,
        controller_key: Any | None = None,
    ) -> None:
        self.transport = transport
        self.positioners = validate_positioners(positioners)
        self.latch_types = tuple(latch_type_for(name) for name in self.positioners)
        self.max_points = max_points_for_columns(len(self.latch_types))
        self.allow_reuse_matching_configuration = bool(
            allow_reuse_matching_configuration
        )
        if read_retries < 0:
            raise ValueError("read_retries 不能为负")
        if max_consecutive_read_errors < 1:
            raise ValueError("max_consecutive_read_errors 至少为 1")
        self.read_retries = int(read_retries)
        self.max_consecutive_read_errors = int(max_consecutive_read_errors)
        self._clock = clock
        self._sleep = sleep
        self.poll_interval_s = float(poll_interval_s)
        self._lease_key = controller_key if controller_key is not None else ("transport", id(transport))

        self._state = "new"
        self._lease_held = False
        self._configuration_owned = False
        self._nb_points: int | None = None
        self._divisor = EXTERNAL_GATHERING_DIVISOR
        self._event_id: int | None = None
        self._started = False
        self._stopped = False
        self._saved = False
        self._event_removed = False
        self._cleanup_report: XpsLatchCleanupReport | None = None
        self._warnings: list[str] = []

    # ------------------------------------------------------------------
    # 基本属性
    # ------------------------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    @property
    def event_id(self) -> int | None:
        return self._event_id

    @property
    def nb_points(self) -> int | None:
        return self._nb_points

    @property
    def divisor(self) -> int:
        return self._divisor

    @property
    def started(self) -> bool:
        return self._started

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def configuration_owned(self) -> bool:
        return self._configuration_owned

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(self._warnings)

    # ------------------------------------------------------------------
    # 传输调用与回读校验工具
    # ------------------------------------------------------------------
    def _call(self, method: str, *args: Any) -> tuple[int, Any]:
        fn = getattr(self.transport, method, None)
        if fn is None:
            raise XpsLatchProtocolError(
                f"传输对象缺少方法 {method}", operation=method
            )
        try:
            result = fn(*args)
        except Exception as exc:
            raise XpsLatchProtocolError(
                f"传输异常 {type(exc).__name__}: {exc}", operation=method
            ) from exc
        if not isinstance(result, (tuple, list)) or len(result) != 2:
            raise XpsLatchProtocolError(
                f"传输返回格式应为 (error, payload)，实际为 {result!r}",
                operation=method,
            )
        err, payload = result
        try:
            err_int = int(err)
        except (TypeError, ValueError) as exc:
            raise XpsLatchProtocolError(
                f"错误码不是整数：{err!r}", operation=method
            ) from exc
        return err_int, payload

    @staticmethod
    def _message(payload: Any) -> str:
        if payload is None:
            return ""
        text = str(payload).strip()
        return text

    def _raise_on_error(
        self,
        err: int,
        payload: Any,
        operation: str,
        *,
        context: str = "",
    ) -> None:
        if err == 0:
            return
        message = self._message(payload)
        text = context or f"XPS 返回错误 {err}"
        # 资源竞争类先归类，便于上层停止并报告。
        if err in (-43, -82) or "running" in message.lower():
            raise XpsLatchConflict(text, operation=operation, code=err, detail=message)
        raise XpsLatchError(text, operation=operation, code=err, detail=message)

    @staticmethod
    def _split_list(raw: Any) -> tuple[str, ...]:
        if raw is None:
            return ()
        text = str(raw).strip()
        if not text:
            return ()
        return tuple(
            part.strip()
            for part in re.split(r"[;,\r\n]+", text)
            if part.strip()
        )

    @staticmethod
    def _parse_count(payload: Any) -> XpsLatchCount:
        if isinstance(payload, (tuple, list)) and len(payload) >= 2:
            current, maximum = int(payload[0]), int(payload[1])
        elif isinstance(payload, str):
            parts = [p.strip() for p in payload.split(",")]
            if len(parts) < 2:
                raise XpsLatchProtocolError(
                    f"计数返回值无法解析：{payload!r}", operation="GatheringExternalCurrentNumberGet"
                )
            current, maximum = int(parts[0]), int(parts[1])
        else:
            raise XpsLatchProtocolError(
                f"计数返回值类型异常：{payload!r}", operation="GatheringExternalCurrentNumberGet"
            )
        if current < 0 or maximum < 0:
            raise XpsLatchProtocolError(
                f"计数为负：current={current}, maximum={maximum}",
                operation="GatheringExternalCurrentNumberGet",
            )
        if maximum < current:
            raise XpsLatchProtocolError(
                f"最大点数小于当前点数：current={current}, maximum={maximum}",
                operation="GatheringExternalCurrentNumberGet",
            )
        return XpsLatchCount(current=current, maximum=maximum)

    @staticmethod
    def _tokens(raw: Any) -> tuple[str, ...]:
        text = str(raw).strip()
        if not text:
            return ()
        return tuple(
            token.strip(" \t\r\n\"'")
            for token in re.split(r"[,;\s]+", text)
            if token.strip(" \t\r\n\"'")
        )

    def _verify_named_config(
        self,
        raw: Any,
        name: str,
        required_params: Sequence[str],
        what: str,
    ) -> str | None:
        """核对 Get 回读。返回 warning（仅能确认名字时）或抛协议错误。

        真实固件的 Get 字符串分隔符/是否省略尾部零未在离线资料中给出。
        因此：必须看到名字；若能看到参数，则必须按顺序看到必需的参数；
        完全看不到参数时仍继续，但显式返回 warning 供上层记录。
        """
        tokens = self._tokens(raw)
        if name not in tokens:
            raise XpsLatchProtocolError(
                f"{what} 回读中没有找到 {name!r}",
                operation="EventExtendedConfigurationGet",
                detail=self._message(raw),
            )
        after = tokens[tokens.index(name) + 1 :]
        if not after:
            return (
                f"{what} 回读只确认了名字 {name}，未返回参数"
                f"（原始：{self._message(raw)}）；参数有效性需现场核对"
            )
        cursor = 0
        for param in required_params:
            try:
                found = after.index(str(param), cursor)
            except ValueError as exc:
                raise XpsLatchProtocolError(
                    f"{what} 回读中未按顺序确认参数 {param!r}",
                    operation="EventExtendedConfigurationGet",
                    detail=self._message(raw),
                ) from exc
            cursor = found + 1
        return None

    # ------------------------------------------------------------------
    # 只读检查
    # ------------------------------------------------------------------
    def inspect(self) -> XpsLatchCapabilities:
        """只读检查当前控制器状态；绝不写入或在控制器上启动任何东西。"""
        return self._inspect(allow_overwrite_existing_data=False, for_configure=False)

    def _inspect(
        self,
        *,
        allow_overwrite_existing_data: bool,
        for_configure: bool,
    ) -> XpsLatchCapabilities:
        errors: list[str] = []
        warnings: list[str] = []
        blockers: list[str] = []

        # 进程内租约冲突
        holder = _lease_holder(self._lease_key)
        if holder is not None and holder is not self:
            blockers.append("同一进程内已有另一个 XpsExternalLatch 持有该控制器租约")

        # 固件版本（可选）
        firmware: str | None = None
        if hasattr(self.transport, "firmware_version_get"):
            err, payload = self._call("firmware_version_get")
            if err == 0:
                firmware = self._message(payload) or None
            else:
                warnings.append(
                    f"FirmwareVersionGet 读取失败（error={err}, {self._message(payload)}）；"
                    "固件支持仍需现场核对"
                )

        # 外部采集类型列表（可选，用于确认两轴 ExternalLatchPosition 是否存在）
        ext_list: tuple[str, ...] | None = None
        ext_list_ok: bool | None = None
        available: tuple[bool | None, bool | None] = (None, None)
        if hasattr(self.transport, "gathering_external_list_get"):
            err, payload = self._call("gathering_external_list_get")
            if err == 0:
                ext_list = self._split_list(payload)
                ext_list_ok = True
                available = tuple(  # type: ignore[assignment]
                    True if item in ext_list else False for item in self.latch_types
                )
                missing = [
                    item for item, ok in zip(self.latch_types, available) if ok is False
                ]
                if missing:
                    blockers.append(
                        "GatheringExternalListGet 中缺少所需类型："
                        + ", ".join(missing)
                    )
            else:
                ext_list_ok = False
                warnings.append(
                    "GatheringExternalListGet 不可用/失败"
                    f"（error={err}, {self._message(payload)}）；"
                    "无法预先确认两轴类型支持"
                )

        # 当前外部采集配置
        configured: bool | None
        configuration: tuple[str, ...] | None
        count: XpsLatchCount | None = None
        err, payload = self._call("gathering_external_configuration_get")
        if err == -32:
            configured = False
            configuration = None
        elif err == 0:
            configured = True
            configuration = self._split_list(payload)
            if not configuration:
                configured = False
                configuration = None
                warnings.append("GatheringExternalConfigurationGet 成功但类型列表为空")
        else:
            configured = None
            configuration = None
            message = self._message(payload)
            errors.append(
                f"GatheringExternalConfigurationGet 失败（error={err}, {message}）"
            )
            blockers.append("无法读取外部采集当前配置，不能安全判断是否冲突")
            configured = None

        matches: bool | None = None
        if configured is True:
            matches = configuration == self.latch_types
            err, payload = self._call("gathering_external_current_number_get")
            if err == 0:
                try:
                    count = self._parse_count(payload)
                except XpsLatchProtocolError as exc:
                    errors.append(str(exc))
                    blockers.append("无法解析外部采集当前计数")
            else:
                errors.append(
                    "GatheringExternalCurrentNumberGet 失败"
                    f"（error={err}, {self._message(payload)}）"
                )
                blockers.append("无法读取外部采集当前计数，不能判断是否已有未取数据")

            if not matches:
                blockers.append(
                    "外部采集已被其他配置占用：" + ";".join(configuration or ())
                )
            elif count is not None and count.current > 0:
                if (
                    for_configure
                    and allow_overwrite_existing_data
                    and self._configuration_owned
                ):
                    warnings.append(
                        "当前外部采集配置与本实例一致，且已有数据但被显式允许覆盖；"
                        "这些旧数据将不再可从控制器缓冲追溯"
                    )
                else:
                    blockers.append(
                        f"外部采集缓冲已有 {count.current} 条数据且当前不是可覆盖状态，"
                        "不能在未确认旧数据已保存/读取前覆盖"
                    )
            elif not self._configuration_owned and not self.allow_reuse_matching_configuration:
                blockers.append(
                    "外部采集已存在与目标相同的配置，但不是本实例创建的；"
                    "默认不复用，避免覆盖其他会话"
                )
            else:
                warnings.append("外部采集已存在与目标相同的配置，将跳过 Set 直接复用")

        # 事件调度器：AllGet 只返回 ID，需要逐个 Get 才能看到 action
        active_ids: tuple[int, ...] = ()
        blocking_ids: list[int] = []
        scheduler_readable = True
        err, payload = self._call("event_extended_all_get")
        if err == -83 or (err == 0 and not self._message(payload)):
            active_ids = ()
        elif err == 0:
            raw_ids = self._tokens(payload)
            parsed: list[int] = []
            for token in raw_ids:
                try:
                    parsed.append(int(token))
                except ValueError:
                    scheduler_readable = False
                    errors.append(f"EventExtendedAllGet 返回了无法解析的事件 ID：{token!r}")
                    break
            if scheduler_readable:
                active_ids = tuple(parsed)
        else:
            scheduler_readable = False
            errors.append(
                f"EventExtendedAllGet 失败（error={err}, {self._message(payload)}）"
            )
        if not scheduler_readable:
            blockers.append("无法读取事件调度器，不能排除事件冲突")

        for event_id in active_ids:
            err, payload = self._call("event_extended_get", event_id)
            if err == 0:
                text = str(payload or "")
                if self._event_id is not None and event_id == self._event_id:
                    continue
                if any(name in text for name in (EXTERNAL_GATHERING_ACTION, "GatheringStop")):
                    blocking_ids.append(event_id)
            elif err == -83:
                warnings.append(f"事件 {event_id} 在读取详情前已自动结束")
            else:
                blockers.append(
                    f"无法读取事件 {event_id} 的 action 详情"
                    f"（error={err}, {self._message(payload)}）"
                )
        if blocking_ids:
            blockers.append(
                "活动事件中存在占用外部采集或会停机 Gathering 的事件："
                + ", ".join(str(i) for i in blocking_ids)
            )
        if scheduler_readable and len(active_ids) >= EVENT_ID_MAX + 1:
            blockers.append("事件调度器已满（最多 50 个事件）")

        # 全局事件配置缓冲（只读诊断；不是活动事件，单独告警）
        pending_trigger: str | None = None
        pending_action: str | None = None
        err, payload = self._call("event_extended_configuration_trigger_get")
        if err == 0:
            pending_trigger = self._message(payload) or None
        elif err != -80:
            warnings.append(
                f"EventExtendedConfigurationTriggerGet 失败（error={err}, {self._message(payload)}）"
            )
        err, payload = self._call("event_extended_configuration_action_get")
        if err == 0:
            pending_action = self._message(payload) or None
            if pending_action and EXTERNAL_GATHERING_ACTION in pending_action:
                warnings.append(
                    "事件配置缓冲当前包含 ExternalGatheringRun；可能是上一次会话遗留，"
                    "也可能是另一个程序已配置但尚未 EventExtendedStart；本适配层将覆盖该缓冲"
                )
        elif err != -81:
            warnings.append(
                f"EventExtendedConfigurationActionGet 失败（error={err}, {self._message(payload)}）"
            )

        # 硬插补系数（只读；非 AnalogInterpolated 编码器会返回错误，属正常）
        factors: list[int | None] = []
        for positioner in self.positioners:
            if not hasattr(self.transport, "positioner_hard_interpolator_factor_get"):
                factors.append(None)
                continue
            err, payload = self._call(
                "positioner_hard_interpolator_factor_get", positioner
            )
            if err == 0:
                try:
                    factors.append(int(payload))
                except (TypeError, ValueError):
                    errors.append(
                        f"PositionerHardInterpolatorFactorGet({positioner}) 返回值异常：{payload!r}"
                    )
                    factors.append(None)
            else:
                factors.append(None)
                warnings.append(
                    f"PositionerHardInterpolatorFactorGet({positioner}) 不可用"
                    f"（error={err}, {self._message(payload)}）；"
                    "若为 RS422 编码器属正常，坐标分辨率仍需现场确认"
                )

        if count is not None and count.maximum > 0:
            warnings.append(
                f"外部采集缓冲当前 current={count.current}, maximum={count.maximum}"
            )

        l = self.latch_types
        cap = XpsLatchCapabilities(
            readonly=True,
            positioners=self.positioners,
            latch_types=l,
            firmware_version=firmware,
            external_type_list=ext_list,
            external_type_list_ok=ext_list_ok,
            latch_types_available=available,
            external_configuration_configured=configured,
            external_configuration=configuration,
            external_configuration_matches=matches,
            external_count=count,
            active_event_ids=active_ids,
            blocking_event_ids=tuple(blocking_ids),
            pending_trigger=pending_trigger,
            pending_action=pending_action,
            interpolator_factors=(factors[0], factors[1]),
            blockers=tuple(blockers),
            warnings=tuple(warnings),
            errors=tuple(errors),
        )
        return cap

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def configure(
        self,
        nb_points: int,
        *,
        divisor: int = EXTERNAL_GATHERING_DIVISOR,
        allow_overwrite_existing_data: bool = False,
    ) -> None:
        """Set 两轴 ExternalLatchPosition 配置并 Get 回读确认。

        * 只允许 new/已清理 状态进入；正在使用中的实例必须先 cleanup。
        * ``divisor`` 必须恰好为 1，否则拒绝，不做自动改分频。
        * 若已有其他配置或活动外部采集事件，抛 ``XpsLatchConflict`` 且不覆盖。
        * 若已有匹配配置但非本实例创建，默认拒绝复用；可通过构造参数
          ``allow_reuse_matching_configuration=True`` 显式允许。
        * 若本实例自己的旧缓冲仍有数据，必须显式
          ``allow_overwrite_existing_data=True`` 才允许覆盖；否则拒绝。
        """
        if self._state not in ("new", "cleaned"):
            raise XpsLatchStateError(
                f"当前状态 {self._state!r} 不允许重新配置；请先 cleanup 并确认无活动采集",
                operation="configure",
            )
        if isinstance(nb_points, bool) or not isinstance(nb_points, int):
            raise ValueError("nb_points 必须是整数")
        if nb_points < 1:
            raise ValueError("nb_points 必须 >= 1")
        if isinstance(divisor, bool) or not isinstance(divisor, int) or divisor != EXTERNAL_GATHERING_DIVISOR:
            raise ValueError(
                f"本适配层固定 Divisor={EXTERNAL_GATHERING_DIVISOR}，拒绝 divisor={divisor!r}"
            )
        if nb_points > self.max_points:
            raise XpsLatchCapacityError(
                f"{nb_points} 点 × {len(self.latch_types)} 列不满足手册“点数×列数 < "
                f"{MAX_EXTERNAL_GATHERING_POINTS}”的保守限制；两列上限为 "
                f"{self.max_points}。手册另处写“最多 {MAX_EXTERNAL_GATHERING_POINTS} "
                "条数据”，实际固件是否接受 500000 点需现场核实；本适配层不越界。",
                operation="configure",
            )

        # 先在只读检查中确认资源状态，再获取进程内租约，避免覆盖。
        inspection = self._inspect(
            allow_overwrite_existing_data=allow_overwrite_existing_data,
            for_configure=True,
        )
        if inspection.blockers:
            raise XpsLatchConflict(
                "；".join(inspection.blockers),
                operation="configure",
                detail="inspect 未发现可安全写入的条件",
            )
        holder = _acquire_lease(self._lease_key, self)
        if holder is not None:
            raise XpsLatchConflict(
                "同一进程内已有另一个 XpsExternalLatch 占用该控制器",
                operation="configure",
            )
        self._lease_held = True
        try:
            need_set = inspection.external_configuration_configured is not True
            if need_set:
                err, payload = self._call(
                    "gathering_external_configuration_set", list(self.latch_types)
                )
                if err != 0:
                    message = self._message(payload)
                    if err == -43:
                        raise XpsLatchConflict(
                            "GatheringExternalConfigurationSet 时外部采集正在运行",
                            operation="configure",
                            code=err,
                            detail=message,
                        )
                    if err == -29:
                        raise XpsLatchProtocolError(
                            "控制器不接受 ExternalLatchPosition 类型（-29）；"
                            "请核对轴名、编码器与固件支持",
                            operation="configure",
                            code=err,
                            detail=message,
                        )
                    raise XpsLatchError(
                        "GatheringExternalConfigurationSet 失败",
                        operation="configure",
                        code=err,
                        detail=message,
                    )

            # 手册要求 Set 后 Get 回读；两列顺序决定数据列顺序，必须严格一致。
            err, payload = self._call("gathering_external_configuration_get")
            if err != 0:
                raise XpsLatchError(
                    "GatheringExternalConfigurationGet 回读失败",
                    operation="configure",
                    code=err,
                    detail=self._message(payload),
                )
            actual = self._split_list(payload)
            if actual != self.latch_types:
                raise XpsLatchProtocolError(
                    "外部采集配置回读与目标不一致",
                    operation="configure",
                    detail=f"expected={self.latch_types!r}, actual={actual!r}",
                )
        except Exception:
            # 配置没有成功确认前不能保留租约；若 Set 已生效，下一次 inspect
            # 会看到匹配配置并按“非本实例创建”规则阻止误用。
            self._lease_held = False
            _release_lease(self._lease_key, self)
            raise

        self._nb_points = int(nb_points)
        self._divisor = int(divisor)
        self._configuration_owned = True
        self._state = "configured"
        self._event_id = None
        self._started = False
        self._stopped = False
        self._saved = False
        self._event_removed = False
        self._warnings.extend(inspection.warnings)
        if inspection.external_count and inspection.external_count.current > 0:
            self._warnings.append(
                "configure 显式允许覆盖已有外部采集缓冲数据"
            )

    def get_configuration(self) -> tuple[str, ...] | None:
        """读取并返回当前外部采集类型；未配置返回 None。"""
        err, payload = self._call("gathering_external_configuration_get")
        if err == -32:
            return None
        if err != 0:
            raise XpsLatchError(
                "GatheringExternalConfigurationGet 失败",
                operation="get_configuration",
                code=err,
                detail=self._message(payload),
            )
        types = self._split_list(payload)
        return types or None

    def convert_row(
        self,
        row: XpsLatchRow,
        x_calibration: XpsLatchAxisCalibration,
        y_calibration: XpsLatchAxisCalibration,
    ) -> XpsLatchCoordinates:
        """用显式逐轴标定转换一行；原始字符串始终保留。

        标定的 positioner 必须与本实例的两轴一致；任何单位、方向、零点、
        比例缺失都会使对应轴输出 None 并给出原因，不做默认 mm 转换。
        """
        if x_calibration.positioner != self.positioners[0]:
            raise ValueError(
                f"X 轴标定 positioner={x_calibration.positioner!r}，"
                f"但本实例为 {self.positioners[0]!r}"
            )
        if y_calibration.positioner != self.positioners[1]:
            raise ValueError(
                f"Y 轴标定 positioner={y_calibration.positioner!r}，"
                f"但本实例为 {self.positioners[1]!r}"
            )
        return convert_latch_row(row, x_calibration, y_calibration)

    # ------------------------------------------------------------------
    # 启动与事件
    # ------------------------------------------------------------------
    def start(self) -> int:
        """配置一次性 Immediate + ExternalGatheringRun(nb_points,1,0,0) 并启动。"""
        if self._state != "configured" or not self._configuration_owned:
            raise XpsLatchStateError(
                f"当前状态 {self._state!r} 不能启动；必须先成功 configure",
                operation="start",
            )
        if self._nb_points is None:
            raise XpsLatchStateError("缺少点数配置", operation="start")

        # 启动前再次只读检查，防止 configure 后出现新的事件冲突。
        inspection = self._inspect(
            allow_overwrite_existing_data=False, for_configure=False
        )
        # 自己的匹配配置不应阻塞；但若配置回读不匹配或出现活动冲突则必须停。
        blockers = [
            b
            for b in inspection.blockers
            if "已存在与目标相同的配置，但不是本实例创建的" not in b
        ]
        if blockers:
            raise XpsLatchConflict(
                "启动前检查发现冲突：" + "；".join(blockers),
                operation="start",
            )

        # 1) 事件触发：Immediate 是一次性事件。
        trigger_params = ("0", "0", "0", "0")
        err, payload = self._call(
            "event_extended_configuration_trigger_set",
            [(IMMEDIATE_EVENT, trigger_params)],
        )
        if err != 0:
            self._raise_on_error(err, payload, "start", context="事件触发配置失败")
        err, payload = self._call("event_extended_configuration_trigger_get")
        if err != 0:
            raise XpsLatchProtocolError(
                "EventExtendedConfigurationTriggerGet 回读失败",
                operation="start",
                code=err,
                detail=self._message(payload),
            )
        warning = self._verify_named_config(payload, IMMEDIATE_EVENT, (), "事件触发")
        if warning:
            self._warnings.append(warning)

        # 2) 动作：ExternalGatheringRun(NbPoints, Divisor=1, 0, 0)。
        action_params = (str(self._nb_points), str(self._divisor), "0", "0")
        err, payload = self._call(
            "event_extended_configuration_action_set",
            [(EXTERNAL_GATHERING_ACTION, action_params)],
        )
        if err != 0:
            self._raise_on_error(err, payload, "start", context="事件动作配置失败")
        err, payload = self._call("event_extended_configuration_action_get")
        if err != 0:
            raise XpsLatchProtocolError(
                "EventExtendedConfigurationActionGet 回读失败",
                operation="start",
                code=err,
                detail=self._message(payload),
            )
        warning = self._verify_named_config(
            payload,
            EXTERNAL_GATHERING_ACTION,
            (str(self._nb_points), str(self._divisor)),
            "事件动作",
        )
        if warning:
            self._warnings.append(warning)

        # 3) 启动事件并保存本实例 event id。注意返回值是 (error, event_id)。
        err, payload = self._call("event_extended_start")
        if err != 0:
            message = self._message(payload)
            if err == -82:
                raise XpsLatchConflict(
                    "事件调度器已满（最多 50 个事件），无法启动外部锁存",
                    operation="start",
                    code=err,
                    detail=message,
                )
            if err in (-80, -81):
                raise XpsLatchProtocolError(
                    "EventExtendedStart 启动时缺少已配置的事件或动作",
                    operation="start",
                    code=err,
                    detail=message,
                )
            raise XpsLatchError(
                "EventExtendedStart 失败",
                operation="start",
                code=err,
                detail=message,
            )
        try:
            event_id = int(payload)
        except (TypeError, ValueError) as exc:
            raise XpsLatchProtocolError(
                f"EventExtendedStart 未返回有效事件编号：{payload!r}",
                operation="start",
            ) from exc
        if event_id == -1 or not (EVENT_ID_MIN <= event_id <= EVENT_ID_MAX):
            raise XpsLatchProtocolError(
                f"EventExtendedStart 返回未定义/越界事件编号：{event_id}",
                operation="start",
            )

        self._event_id = event_id
        self._started = True
        self._stopped = False
        self._saved = False
        self._event_removed = False
        self._state = "started"
        self._warnings.extend(inspection.warnings)
        return event_id

    # ------------------------------------------------------------------
    # 计数与等待
    # ------------------------------------------------------------------
    def get_count(self) -> XpsLatchCount:
        """读取 current/maximum；不修改采集状态。"""
        if not self._configuration_owned:
            raise XpsLatchStateError(
                "尚未由本实例配置外部采集，不能读取计数", operation="get_count"
            )
        err, payload = self._call("gathering_external_current_number_get")
        if err == -32:
            raise XpsLatchStateError(
                "外部采集未配置（-32），可能已被其他会话清除",
                operation="get_count",
                code=err,
                detail=self._message(payload),
            )
        if err != 0:
            raise XpsLatchError(
                "GatheringExternalCurrentNumberGet 失败",
                operation="get_count",
                code=err,
                detail=self._message(payload),
            )
        return self._parse_count(payload)

    def wait_for_count(
        self,
        target: int,
        timeout_s: float,
        *,
        poll_interval_s: float | None = None,
    ) -> XpsLatchCount:
        """轮询 current，直到 >= target；超时抛 XpsLatchTimeout（不截断/不补齐）。

        轮询只用于等待/诊断，不替代硬件锁存，也不能用于重建触发时刻。
        """
        if isinstance(target, bool) or not isinstance(target, int) or target < 0:
            raise ValueError("target 必须是非负整数")
        if self._nb_points is not None and target > self._nb_points:
            raise ValueError("target 不能大于已配置的 nb_points")
        if timeout_s < 0:
            raise ValueError("timeout_s 不能为负")
        interval = self.poll_interval_s if poll_interval_s is None else float(poll_interval_s)
        if interval < 0:
            raise ValueError("poll_interval_s 不能为负")
        start = self._clock()
        while True:
            count = self.get_count()
            if count.current >= target:
                return count
            elapsed = self._clock() - start
            if elapsed >= timeout_s:
                raise XpsLatchTimeout(
                    "等待外部锁存事件计数超时；当前数据保留，不会自动截断或补齐",
                    current=count.current,
                    target=target,
                    elapsed_s=elapsed,
                    operation="wait_for_count",
                )
            self._sleep(interval)

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def _require_our_configuration(self) -> None:
        err, payload = self._call("gathering_external_configuration_get")
        if err == -32:
            raise XpsLatchStateError(
                "外部采集未配置（-32）", operation="read_rows", code=err
            )
        if err != 0:
            raise XpsLatchError(
                "GatheringExternalConfigurationGet 失败",
                operation="read_rows",
                code=err,
                detail=self._message(payload),
            )
        actual = self._split_list(payload)
        if actual != self.latch_types:
            raise XpsLatchStateError(
                "外部采集配置已被改变，不能按本实例两轴语义解释数据",
                operation="read_rows",
                detail=f"expected={self.latch_types!r}, actual={actual!r}",
            )

    def read_rows(
        self,
        start_index: int = 0,
        count: int | None = None,
        *,
        allow_partial: bool = False,
        retries: int | None = None,
    ) -> XpsLatchReadResult:
        """批量读取外部锁存缓冲（内部逐行调用 GatheringExternalDataGet）。

        * API 只提供单行 Get；这里下标从 0 起算，按 current 计数循环。
        * 若请求范围超出 current：默认抛 XpsLatchStateError；``allow_partial``
          时返回已有行并写 shortfall issue，绝不补齐。
        * 单行读取/解析失败会记入 issues，保留原始行文本（如可得），该行不进入
          rows；不会用 NaN、0 或邻近值填充。
        * 返回值没有时间戳，也没有帧配对结论。
        """
        if not self._configuration_owned:
            raise XpsLatchStateError(
                "尚未由本实例配置外部采集，不能读取", operation="read_rows"
            )
        if self._state not in ("configured", "started", "stopped"):
            raise XpsLatchStateError(
                f"当前状态 {self._state!r} 不允许读取", operation="read_rows"
            )
        if isinstance(start_index, bool) or not isinstance(start_index, int) or start_index < 0:
            raise ValueError("start_index 必须是 >=0 的整数")
        if count is not None and (
            isinstance(count, bool) or not isinstance(count, int) or count < 0
        ):
            raise ValueError("count 必须是非负整数或 None")
        retries = self.read_retries if retries is None else int(retries)
        if retries < 0:
            raise ValueError("retries 不能为负")

        self._require_our_configuration()
        count_info = self.get_count()
        current = count_info.current
        available = current - start_index
        if available < 0:
            raise XpsLatchStateError(
                f"起始下标 {start_index} 大于当前计数 {current}；缓冲可能已被重置",
                operation="read_rows",
                detail=str(count_info.to_dict()),
            )

        issues: list[XpsLatchReadIssue] = []
        truncated = False
        if count is None:
            requested = available
            effective = available
        else:
            requested = count
            if count > available:
                if not allow_partial:
                    raise XpsLatchStateError(
                        f"请求读取 {count} 行（start={start_index}）但当前只有 "
                        f"{available} 行；为避免误补齐，默认拒绝，需显式 allow_partial",
                        operation="read_rows",
                        detail=str(count_info.to_dict()),
                    )
                effective = available
                truncated = True
                issues.append(
                    XpsLatchReadIssue(
                        index=None,
                        kind="shortfall",
                        message=(
                            f"请求 {count} 行但当前只有 {available} 行可用；"
                            "未读区间已标记，禁止补齐"
                        ),
                    )
                )
            else:
                effective = count

        rows: list[XpsLatchRow] = []
        consecutive_errors = 0
        end_index = start_index + effective
        i = start_index
        while i < end_index:
            last_error: tuple[int, str] | None = None
            line: Any = None
            ok = False
            for attempt in range(retries + 1):
                err, payload = self._call("gathering_external_data_get", i)
                if err == 0:
                    line = payload
                    ok = True
                    break
                last_error = (err, self._message(payload))
                if attempt < retries:
                    continue
            if not ok:
                assert last_error is not None
                err_code, message = last_error
                issues.append(
                    XpsLatchReadIssue(
                        index=i,
                        kind="transport_error",
                        message=(
                            f"GatheringExternalDataGet({i}) 失败：{message}"
                            f"（error={err_code}）"
                        ),
                        code=err_code,
                    )
                )
                consecutive_errors += 1
                if consecutive_errors >= self.max_consecutive_read_errors:
                    remaining = end_index - i - 1
                    issues.append(
                        XpsLatchReadIssue(
                            index=None,
                            kind="batch_aborted",
                            message=(
                                f"连续 {consecutive_errors} 行读取失败；"
                                f"index {i + 1}..{end_index - 1}（{remaining} 行）未读取，"
                                "保留为缺失，不补齐"
                            ),
                        )
                    )
                    truncated = True
                    break
                i += 1
                continue
            consecutive_errors = 0

            if not isinstance(line, str):
                issues.append(
                    XpsLatchReadIssue(
                        index=i,
                        kind="invalid_payload",
                        message=f"GatheringExternalDataGet({i}) 返回非字符串：{line!r}",
                    )
                )
                i += 1
                continue
            raw_line = line.rstrip("\r\n")
            tokens = raw_line.split(";")
            if len(tokens) != len(self.latch_types):
                issues.append(
                    XpsLatchReadIssue(
                        index=i,
                        kind="wrong_column_count",
                        message=(
                            f"期望 {len(self.latch_types)} 列，实际 {len(tokens)} 列"
                        ),
                        raw_line=raw_line,
                    )
                )
                i += 1
                continue
            try:
                raw_x = tokens[0]
                raw_y = tokens[1]
                x = float(raw_x.strip())
                y = float(raw_y.strip())
            except (TypeError, ValueError):
                issues.append(
                    XpsLatchReadIssue(
                        index=i,
                        kind="invalid_number",
                        message="两轴值不是可解析的有限数字",
                        raw_line=raw_line,
                    )
                )
                i += 1
                continue
            if not (math.isfinite(x) and math.isfinite(y)):
                issues.append(
                    XpsLatchReadIssue(
                        index=i,
                        kind="non_finite_number",
                        message="两轴值包含 NaN/Inf，不能作为锁存坐标",
                        raw_line=raw_line,
                    )
                )
                i += 1
                continue
            rows.append(
                XpsLatchRow(
                    index=i,
                    raw_line=raw_line,
                    raw_x=raw_x,
                    raw_y=raw_y,
                    x=x,
                    y=y,
                )
            )
            i += 1

        return XpsLatchReadResult(
            start_index=start_index,
            requested=requested,
            count_at_start=current,
            rows=tuple(rows),
            issues=tuple(issues),
            truncated=truncated,
        )

    def read_all(self, *, allow_partial: bool = False) -> XpsLatchReadResult:
        """从下标 0 读取当前缓冲内的全部行。"""
        return self.read_rows(0, None, allow_partial=allow_partial)

    # ------------------------------------------------------------------
    # 停止、清理
    # ------------------------------------------------------------------
    def stop_and_save(self) -> XpsLatchStopResult:
        """停止本实例外部采集并保存（GatheringExternalStopAndSave）。

        只允许在已 start 后调用；重复调用幂等。绝不调用 GatheringStop /
        GatheringStopAndSave。若控制器因 0 数据返回 -30，会抛异常且采集可能
        仍处于待触发状态；本适配层不会用会停止内部 Gathering 的命令去补救。
        """
        if not self._started:
            raise XpsLatchStateError(
                "本实例尚未启动外部采集，不能 stop_and_save", operation="stop_and_save"
            )
        if self._stopped:
            return XpsLatchStopResult(stopped=True, saved=self._saved, already_stopped=True)
        if not self._configuration_owned:
            raise XpsLatchStateError(
                "不是本实例配置的外部采集，拒绝停止", operation="stop_and_save"
            )
        err, payload = self._call("gathering_external_stop_and_save")
        if err != 0:
            message = self._message(payload)
            if err == -30:
                raise XpsLatchStateError(
                    "GatheringExternalStopAndSave 返回 -30（无数据或未启动）；"
                    "采集可能仍待触发，不能用 GatheringStop 在不影响内部 Gathering "
                    "的前提下补救，请保留现场记录并核对",
                    operation="stop_and_save",
                    code=err,
                    detail=message,
                )
            raise XpsLatchError(
                "GatheringExternalStopAndSave 失败",
                operation="stop_and_save",
                code=err,
                detail=message,
            )
        self._stopped = True
        self._saved = True
        self._state = "stopped"
        return XpsLatchStopResult(stopped=True, saved=True, already_stopped=False)

    def remove_event(self) -> tuple[bool, bool]:
        """只删除本实例的 event id；返回 (removed, already_absent)。

        事件不存在（-83）视为已经自动移除（Immediate 触发的正常情况）。
        绝不传 -1，以免清掉其他会话的事件。
        """
        if self._event_id is None:
            return False, False
        if self._event_removed:
            return False, True
        err, payload = self._call("event_extended_remove", self._event_id)
        if err == 0:
            self._event_removed = True
            return True, False
        if err == -83:
            self._event_removed = True
            return False, True
        if err == -17:
            raise XpsLatchProtocolError(
                f"EventExtendedRemove 拒绝事件编号 {self._event_id}（-17）",
                operation="remove_event",
                code=err,
                detail=self._message(payload),
            )
        raise XpsLatchError(
            f"EventExtendedRemove({self._event_id}) 失败",
            operation="remove_event",
            code=err,
            detail=self._message(payload),
        )

    def cleanup(self) -> XpsLatchCleanupReport:
        """只清理自身资源，并返回可审计报告。

        行为：
          * 已启动未停止：先调用 GatheringExternalStopAndSave；失败则记录并
            保留进程内租约，不调用 GatheringStop 等全局命令；
          * 删除本实例 event id（仅此 id，已自动消失的 -83 视为正常）；
          * 不删除/改写外部采集配置（手册没有提供仅清除外部配置且安全的
            “unconfigure” API），只在报告中给出当前是否仍配置；
          * 清理失败不抛异常而写入报告，调用方必须检查 ``report.ok``。
        """
        if self._state == "cleaned" and not self._lease_held:
            return XpsLatchCleanupReport(
                event_id=self._event_id,
                event_remove_attempted=False,
                event_removed=self._event_removed,
                event_already_absent=self._event_removed,
                stop_attempted=False,
                stopped=self._stopped,
                stop_error=None,
                gathering_residual_risk=False,
                configuration_still_configured=None,
                lease_released=False,
                errors=(),
                warnings=("already cleaned",),
            )

        errors: list[str] = []
        warnings: list[str] = [STOP_AND_SAVE_WARNING]
        event_remove_attempted = False
        event_removed = self._event_removed
        event_already_absent = False
        stop_attempted = False
        stop_error: str | None = None

        if self._started and not self._stopped:
            stop_attempted = True
            try:
                self.stop_and_save()
            except Exception as exc:
                stop_error = str(exc)
                errors.append(stop_error)
                warnings.append(
                    "停止/保存失败，外部采集可能仍待触发；本适配层不会调用 "
                    "GatheringStop/GatheringStopAndSave/GatheringReset。"
                    "请勿在未核对的情况下重试启动或覆盖配置。"
                )

        if self._event_id is not None and not self._event_removed:
            event_remove_attempted = True
            try:
                removed, absent = self.remove_event()
                event_removed = self._event_removed
                event_already_absent = absent
                if removed:
                    warnings.append(f"已删除本实例事件 {self._event_id}")
                elif absent:
                    warnings.append(
                        f"本实例事件 {self._event_id} 已自动结束（-83），无需删除"
                    )
            except Exception as exc:
                errors.append(str(exc))

        configuration_still: bool | None = None
        try:
            err, payload = self._call("gathering_external_configuration_get")
            if err == 0:
                configuration_still = True
            elif err == -32:
                configuration_still = False
            else:
                warnings.append(
                    "清理时无法确认外部采集配置状态"
                    f"（error={err}, {self._message(payload)}）"
                )
        except Exception as exc:
            warnings.append(f"清理时读取外部采集配置异常：{exc}")

        residual = bool(
            (self._started and not self._stopped)
            or (self._event_id is not None and not self._event_removed)
        )
        # 只释放进程内租约；没有残留风险时。
        lease_released = False
        if not residual and self._lease_held:
            lease_released = _release_lease(self._lease_key, self)
            self._lease_held = not lease_released
        if residual:
            warnings.append(
                "进程内租约保留，防止同一进程继续占用仍可能待触发的采集；"
                "跨进程占用无法被本模块检测。"
            )
            self._state = "cleanup_incomplete"
        else:
            self._state = "cleaned"

        if self._started and self._stopped:
            warnings.append(
                "外部采集文件已保存在控制器 Public 目录（ExternalGathering.dat 会被同名覆盖）；"
                "本适配层未下载/重命名该文件。"
            )

        report = XpsLatchCleanupReport(
            event_id=self._event_id,
            event_remove_attempted=event_remove_attempted,
            event_removed=event_removed,
            event_already_absent=event_already_absent,
            stop_attempted=stop_attempted,
            stopped=self._stopped,
            stop_error=stop_error,
            gathering_residual_risk=residual,
            configuration_still_configured=configuration_still,
            lease_released=lease_released,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )
        self._cleanup_report = report
        return report

    def close(self) -> XpsLatchCleanupReport:
        return self.cleanup()

    def __enter__(self) -> "XpsExternalLatch":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            self.cleanup()
        except Exception:
            # 清理报告已尽可能记录；不要掩盖上下文中的原始异常。
            pass
        return False
