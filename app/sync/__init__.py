"""采集同步相关模块。

本文件当前导出 XPS-D 外部锁存适配层与离线 Mock 的公开符号（其他同步模块
由各自文件提供）。XPS 适配层不连接任何控制器，也不导入 `newportxps`；
真实连接由调用方通过既有 motion 对象注入。
"""

from .pipeline import (
    SYNC_FILES,
    estimate_motion_rows,
    normalize_frames,
    normalize_latches,
    write_sync_outputs,
)
from .offline_process import process_offline
from .xps_latch import (
    LATCH_ROWS_HAVE_TIMESTAMP,
    MAX_EXTERNAL_GATHERING_POINTS,
    MAX_EXTERNAL_GATHERING_TYPES,
    XpsDriverTransport,
    XpsExternalLatch,
    XpsLatchAxisCalibration,
    XpsLatchCapabilities,
    XpsLatchCapacityError,
    XpsLatchCleanupReport,
    XpsLatchConflict,
    XpsLatchCoordinates,
    XpsLatchCount,
    XpsLatchError,
    XpsLatchProtocolError,
    XpsLatchReadIssue,
    XpsLatchReadResult,
    XpsLatchRow,
    XpsLatchStateError,
    XpsLatchStopResult,
    XpsLatchTimeout,
    convert_latch_row,
    latch_type_for,
    max_points_for_columns,
    validate_positioners,
)

__all__ = [
    "SYNC_FILES",
    "write_sync_outputs",
    "normalize_frames",
    "normalize_latches",
    "estimate_motion_rows",
    "process_offline",
    "LATCH_ROWS_HAVE_TIMESTAMP",
    "MAX_EXTERNAL_GATHERING_POINTS",
    "MAX_EXTERNAL_GATHERING_TYPES",
    "XpsDriverTransport",
    "XpsExternalLatch",
    "XpsLatchAxisCalibration",
    "XpsLatchCapabilities",
    "XpsLatchCapacityError",
    "XpsLatchCleanupReport",
    "XpsLatchConflict",
    "XpsLatchCoordinates",
    "XpsLatchCount",
    "XpsLatchError",
    "XpsLatchProtocolError",
    "XpsLatchReadIssue",
    "XpsLatchReadResult",
    "XpsLatchRow",
    "XpsLatchStateError",
    "XpsLatchStopResult",
    "XpsLatchTimeout",
    "convert_latch_row",
    "latch_type_for",
    "max_points_for_columns",
    "validate_positioners",
]
