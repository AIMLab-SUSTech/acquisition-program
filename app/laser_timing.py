"""Pure timing model shared by the laser controller and field-script budgets.

The controller's retry/confirmation timing and the field-script cleanup
reserve must be derived from the same parameter set.  This module has no
hardware/serial dependency so it can be imported by dry-run planning code.
The overhead allowances are explicit planning margins, not hard real-time
upper bounds (serial write/flush, OS scheduling and camera frame reads can
block longer under faults).
"""
from __future__ import annotations

import math
from typing import Any, Mapping

# Serial transaction waits used by LaserController.
ACTION_COMMAND_WAIT_S = 0.60
POWER_COMMAND_WAIT_S = 0.25

# LaserController retry/confirmation defaults.
DEFAULT_ON_ACTION_ATTEMPTS = 1
DEFAULT_ACTION_ATTEMPTS = 3
DEFAULT_STATUS_QUERIES_PER_ATTEMPT = 3
DEFAULT_STABLE_READS_REQUIRED = 2
DEFAULT_ACTION_SETTLE_S = 0.20
DEFAULT_STATUS_WAIT_S = 0.35
DEFAULT_STATUS_INTERVAL_S = 0.12
DEFAULT_ACTION_RETRY_INTERVAL_S = 0.20

# Planning allowances beyond the controller's intentional waits.  These cover
# serial write/flush/parse, OS scheduling, and one camera frame-read window
# competing with cleanup.  They are deliberately conservative but are NOT
# verifiable hard bounds for blocked drivers or suspended processes.
SERIAL_IO_OVERHEAD_PER_TRANSACTION_S = 0.10
SCHEDULING_OVERHEAD_S = 0.50
CAPTURE_FRAME_READ_ALLOWANCE_S = 0.50


def _number(source: Any, name: str, default: float) -> float:
    if source is None:
        value = default
    elif isinstance(source, Mapping):
        value = source.get(name, default)
    else:
        value = getattr(source, name, default)
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}"
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(
            f"{name} must be a finite non-negative number, got {value!r}"
        )
    return number


def cleanup_budget_breakdown(controller: Any = None) -> dict[str, Any]:
    """Derive the worst-case zero+off cleanup budget from controller timing.

    ``controller`` may be a LaserController-like object, a mapping, or None
    (default controller values).  The worst case is every off attempt/query
    failing; a successful last pair finishes earlier and is also covered.
    """
    attempts = int(_number(
        controller, "action_attempts", DEFAULT_ACTION_ATTEMPTS
    ))
    queries_per_attempt = int(_number(
        controller, "status_queries_per_attempt",
        DEFAULT_STATUS_QUERIES_PER_ATTEMPT,
    ))
    stable_reads = int(_number(
        controller, "stable_reads_required", DEFAULT_STABLE_READS_REQUIRED
    ))
    if attempts < 1 or queries_per_attempt < 1 or stable_reads < 1:
        raise ValueError(
            "action_attempts, status_queries_per_attempt and "
            "stable_reads_required must be positive integers"
        )
    action_settle = _number(
        controller, "action_settle_s", DEFAULT_ACTION_SETTLE_S
    )
    status_wait = _number(
        controller, "status_wait_s", DEFAULT_STATUS_WAIT_S
    )
    status_interval = _number(
        controller, "status_interval_s", DEFAULT_STATUS_INTERVAL_S
    )
    retry_interval = _number(
        controller, "action_retry_interval_s",
        DEFAULT_ACTION_RETRY_INTERVAL_S,
    )
    # Worst case exhausts all off attempts, including the status interval
    # after every failed final query in each attempt.
    query_count = attempts * queries_per_attempt
    transaction_count = 1 + attempts + query_count
    off_wait_s = attempts * (
        ACTION_COMMAND_WAIT_S
        + action_settle
        + queries_per_attempt * status_wait
        + queries_per_attempt * status_interval
    ) + max(0, attempts - 1) * retry_interval
    controller_wait_s = POWER_COMMAND_WAIT_S + off_wait_s
    serial_io_s = transaction_count * SERIAL_IO_OVERHEAD_PER_TRANSACTION_S
    scheduling_s = SCHEDULING_OVERHEAD_S
    capture_read_s = CAPTURE_FRAME_READ_ALLOWANCE_S
    total_raw = controller_wait_s + serial_io_s + scheduling_s + capture_read_s
    total_s = math.ceil(round(total_raw * 100, 6)) / 100.0
    return {
        "total_s": total_s,
        "controller_wait_s": round(controller_wait_s, 6),
        "serial_io_s": round(serial_io_s, 6),
        "scheduling_s": round(scheduling_s, 6),
        "capture_read_s": round(capture_read_s, 6),
        "power_command_wait_s": POWER_COMMAND_WAIT_S,
        "action_command_wait_s": ACTION_COMMAND_WAIT_S,
        "action_attempts": attempts,
        "status_queries_per_attempt": queries_per_attempt,
        "status_query_count": query_count,
        "transaction_count": transaction_count,
        "stable_reads_required": stable_reads,
        "off_action_settle_s": action_settle,
        "status_wait_s": status_wait,
        "status_interval_s": status_interval,
        "action_retry_interval_s": retry_interval,
        "serial_io_per_transaction_s": SERIAL_IO_OVERHEAD_PER_TRANSACTION_S,
        "limitations": (
            "Planning allowance, not a hard real-time bound; blocked serial "
            "writes/flush, OS suspension or camera frame reads can exceed it. "
            "Controller retries/confirmation remain unchanged."
        ),
    }
