"""YSL SC-5-FC 超连续谱光源串口控制。

协议来自厂家 SuperContinuumController 的串口帧：
    55 AA 01 <cmd> 01 <data> <chk> 0D

常用命令：
    开光  55 AA 01 02 01 0B F1 0D
    关光  55 AA 01 02 01 B0 4C 0D
    状态  55 AA 01 06 01 0C EC 0D
    ID    55 AA 01 0A 01 01 F3 0D
    功率  55 AA 01 08 01 <pct> <chk> 0D

只做开光/关光/功率/状态查询，不做时间解锁或固件写入。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import serial
from serial.tools import list_ports

from laser_timing import (
    ACTION_COMMAND_WAIT_S,
    DEFAULT_ACTION_ATTEMPTS,
    DEFAULT_ACTION_RETRY_INTERVAL_S,
    DEFAULT_ACTION_SETTLE_S,
    DEFAULT_ON_ACTION_ATTEMPTS,
    DEFAULT_STABLE_READS_REQUIRED,
    DEFAULT_STATUS_INTERVAL_S,
    DEFAULT_STATUS_QUERIES_PER_ATTEMPT,
    DEFAULT_STATUS_WAIT_S,
    POWER_COMMAND_WAIT_S,
    cleanup_budget_breakdown,
)

FRAME_PREFIX = bytes([0x55, 0xAA, 0x01])
FRAME_END = 0x0D

CMD_LASER = 0x02
CMD_STATUS = 0x06
CMD_POWER = 0x08
CMD_ID = 0x0A
CMD_STATE = 0x05

LASER_ON_DATA = 0x0B
LASER_OFF_DATA = 0xB0
LASER_ON_FRAME = bytes.fromhex("55 AA 01 02 01 0B F1 0D")
LASER_OFF_FRAME = bytes.fromhex("55 AA 01 02 01 B0 4C 0D")
STATUS_QUERY_FRAME = bytes.fromhex("55 AA 01 06 01 0C EC 0D")


class LaserError(RuntimeError):
    pass


def _checksum(frame: bytearray) -> int:
    """厂家命令帧的校验字节（从历史日志反推）。"""
    return (0x100 - (sum(frame[2:6]) & 0xFF)) & 0xFF


def _frame(cmd: int, data: int) -> bytes:
    body = bytearray([0x55, 0xAA, 0x01, cmd, 0x01, data])
    body.append((0xFB - data) & 0xFF)
    body.append(FRAME_END)
    return bytes(body)


class LaserController:
    """串口控制器。所有调用都串行化。"""

    def __init__(self) -> None:
        self._ser: serial.Serial | None = None
        self._lock = threading.RLock()
        self.port = ""
        self.info = ""
        self.state = "unknown"
        # No power value is confirmed until a valid device frame is received.
        # power = last valid device readback; power_requested = last command
        # request; power_query_valid = whether the CURRENT transaction/query
        # produced a valid power readback.  Never copy a request or an old
        # cached value into a fresh confirmation.
        self.power: int | None = None
        self.power_requested: int | None = None
        self.power_query_valid = False
        # High-resolution monotonic host timestamps for ordering fresh power
        # readbacks.  On Windows time.monotonic() has ~15.6 ms resolution;
        # perf_counter() distinguishes back-to-back transactions.
        self.power_read_at_monotonic: float | None = None
        self.power_read_at_wall: float | None = None
        self.power_readback_matches_request: bool | None = None
        self.error = 0
        self.last_power_transaction: dict[str, Any] | None = None
        self.last_frame_parse: dict[str, Any] | None = None
        # query_all() parses all batches before committing state/power once.
        self._defer_cache_commit = False
        # A laser_on/off transaction is split into three independent facts:
        # 1) command write success, 2) a fresh stable device state, and
        # 3) (in field tests only) camera optical response.  The controller
        # records (1) and (2) in last_transaction; it never uses a cached state
        # as confirmation and never infers "off" from a dark camera image.
        # ON is sent once per call: if the state remains inconsistent, return
        # unconfirmed and let the upper layer lock the task rather than
        # blindly re-issuing emission commands.  OFF, being fail-safe, may be
        # resent up to action_attempts times to obtain a stable off state.
        self.on_action_attempts = DEFAULT_ON_ACTION_ATTEMPTS
        self.action_attempts = DEFAULT_ACTION_ATTEMPTS
        self.status_queries_per_attempt = DEFAULT_STATUS_QUERIES_PER_ATTEMPT
        self.stable_reads_required = DEFAULT_STABLE_READS_REQUIRED
        self.action_settle_s = DEFAULT_ACTION_SETTLE_S
        self.status_wait_s = DEFAULT_STATUS_WAIT_S
        self.status_interval_s = DEFAULT_STATUS_INTERVAL_S
        self.action_retry_interval_s = DEFAULT_ACTION_RETRY_INTERVAL_S
        self.last_transaction: dict[str, Any] | None = None

    def cleanup_timing(self) -> dict[str, Any]:
        """Cleanup budget derived from this instance's retry parameters."""
        return cleanup_budget_breakdown(self)

    @staticmethod
    def ports() -> list[str]:
        return [p.device for p in list_ports.comports()]

    @property
    def connected(self) -> bool:
        return bool(self._ser and self._ser.is_open)

    def connect(self, port: str, baudrate: int = 9600) -> None:
        self.close()
        try:
            self._ser = serial.Serial(port, baudrate, timeout=0.25, write_timeout=0.5)
        except Exception as exc:
            raise LaserError(f"打开 {port} 失败: {exc}") from exc
        self.port = port
        self._ser.reset_input_buffer()
        self._ser.reset_output_buffer()
        time.sleep(0.1)
        self.query_all()

    def close(self) -> None:
        with self._lock:
            if self._ser:
                try:
                    self._ser.close()
                except Exception:
                    pass
            self._ser = None
            self.port = ""

    # ------------------------------------------------------------------
    def _read_frames(self, wait_s: float = 0.35) -> list[bytes]:
        if not self.connected:
            return []
        end = time.monotonic() + wait_s
        buf = bytearray()
        while time.monotonic() < end:
            try:
                n = self._ser.in_waiting
                if n:
                    buf.extend(self._ser.read(n))
                else:
                    time.sleep(0.01)
            except Exception:
                break
        # Standard responses (AA 55 01 ... ) are fixed 8 bytes; their data or
        # checksum byte may be 0D, so do not split them at the first 0D.  Text
        # info frames (AA 55 53 ...) remain 0D-terminated.
        frames: list[bytes] = []
        i = 0
        size = len(buf)
        while i + 1 < size:
            if buf[i] != 0xAA or buf[i + 1] != 0x55:
                i += 1
                continue
            if i + 2 >= size:
                break
            if buf[i + 2] == 0x53:  # ASCII info text
                j = buf.find(0x0D, i + 3)
                if j < 0:
                    break
                frames.append(bytes(buf[i : j + 1]))
                i = j + 1
                continue
            if buf[i + 2] == 0x01:  # fixed-length standard response
                if i + 8 > size:
                    break
                candidate = bytes(buf[i : i + 8])
                if candidate[7] != FRAME_END:
                    # Truncated/misaligned/noisy header: resynchronize.
                    i += 1
                    continue
                frames.append(candidate)
                i += 8
                continue
            # Unknown AA55 response type: retain old 0D framing fallback.
            j = buf.find(0x0D, i + 3)
            if j < 0:
                break
            frames.append(bytes(buf[i : j + 1]))
            i = j + 1
        return frames

    def _send(self, frame: bytes, wait_s: float = 0.35) -> list[bytes]:
        with self._lock:
            if not self.connected:
                raise LaserError("激光器串口未连接")
            try:
                self._ser.reset_input_buffer()
                self._ser.write(frame)
                self._ser.flush()
            except Exception as exc:
                raise LaserError(f"串口写入失败: {exc}") from exc
            frames = self._read_frames(wait_s)
        self._update_state(frames)
        return frames

    @staticmethod
    def _valid_response_frame(frame: bytes) -> bool:
        """Validate a factory-style response frame (AA 55 ... checksum 0D)."""
        if len(frame) != 8:
            return False
        if frame[0] != 0xAA or frame[1] != 0x55:
            return False
        if frame[2] != 0x01 or frame[4] != 0x01 or frame[7] != FRAME_END:
            return False
        return frame[6] == _checksum(bytearray(frame[:6]))

    def _evaluate_frames(self, frames: list[bytes]) -> dict[str, Any]:
        """Parse one response batch and expose validity/conflict evidence.

        State frames must have the complete response shape (8 bytes, AA 55
        header, checksum and 0D terminator).  State frames that are short,
        checksum-invalid, have an unknown value, or conflict within the same
        response force state="unknown"; a malformed state frame is never used.
        """
        state_values: list[str] = []
        invalid_state_frames: list[str] = []
        power_values: list[int] = []
        invalid_power_frames: list[str] = []
        for frame in frames:
            if len(frame) >= 3 and frame[0] == 0xAA and frame[1] == 0x55:
                if frame[2] == 0x53:
                    try:
                        self.info = frame[2:-1].decode("ascii", "ignore").strip()
                    except Exception:
                        pass
                    continue
                if frame[2] != 0x01 or len(frame) < 4:
                    continue
                cmd = frame[3]
                valid = self._valid_response_frame(frame)
                if cmd == CMD_LASER:
                    if not valid:
                        invalid_state_frames.append(frame.hex(" "))
                        continue
                    if frame[5] == LASER_ON_DATA:
                        state_values.append("on")
                    elif frame[5] == LASER_OFF_DATA:
                        state_values.append("off")
                    else:
                        invalid_state_frames.append(frame.hex(" "))
                elif cmd == CMD_POWER:
                    if not valid:
                        invalid_power_frames.append(frame.hex(" "))
                        continue
                    value = int(frame[5])
                    if 0 <= value <= 100:
                        power_values.append(value)
                    else:
                        invalid_power_frames.append(frame.hex(" "))
                elif cmd == 0x03 and valid:
                    self.error = int(frame[5])
        state_conflict = len(set(state_values)) > 1
        defer_commit = bool(getattr(self, "_defer_cache_commit", False))
        if not defer_commit:
            if invalid_state_frames or state_conflict:
                self.state = "unknown"
            elif state_values:
                self.state = state_values[-1]
        # If no state frame is present, leave state untouched; callers that
        # need a fresh query invalidate their cache before sending it.
        power_conflict = len(set(power_values)) > 1
        power_batch_invalid = bool(invalid_power_frames)
        if (not defer_commit and power_values and not power_conflict
                and not power_batch_invalid):
            self.power = power_values[-1]
            self.power_read_at_monotonic = time.perf_counter()
            self.power_read_at_wall = time.time()
        parsed = {
            "state_values": list(state_values),
            "invalid_state_frames": list(invalid_state_frames),
            "state_conflict": bool(state_conflict),
            "power_values": list(power_values),
            "invalid_power_frames": list(invalid_power_frames),
            "power_conflict": bool(power_conflict),
            "power_batch_invalid": bool(power_batch_invalid),
            "state_after": self.state,
            "power_after": self.power,
        }
        self.last_frame_parse = parsed
        return parsed

    def _update_state(self, frames: list[bytes]) -> dict[str, Any]:
        return self._evaluate_frames(frames)

    # ------------------------------------------------------------------
    def query_all(self) -> dict[str, Any]:
        # Parse the whole query into local aggregates first; commit only after
        # all batches are known.  This prevents a cross-batch on/off or
        # 50/0 conflict from leaving the last batch as a confirmed result.
        previous_power = self.power
        previous_power_mono = self.power_read_at_monotonic
        previous_power_wall = self.power_read_at_wall
        self.state = "unknown"
        self.power_query_valid = False
        self.power_readback_matches_request = None
        state_values: list[str] = []
        invalid_state_frames: list[str] = []
        power_values: list[int] = []
        invalid_power_frames: list[str] = []
        query_errors: list[str] = []
        self._defer_cache_commit = True
        try:
            for query_frame in (
                STATUS_QUERY_FRAME,
                bytes.fromhex("55 AA 01 0A 01 01 F3 0D"),
                bytes.fromhex("55 AA 01 05 01 01 F8 0D"),
                b"CU?\r",
            ):
                try:
                    batch = self._send(query_frame)
                except Exception as exc:
                    if query_frame == b"CU?\r":
                        query_errors.append(str(exc))
                        continue
                    raise
                parsed = self._evaluate_frames(batch)
                state_values.extend(parsed.get("state_values", []))
                invalid_state_frames.extend(parsed.get("invalid_state_frames", []))
                power_values.extend(parsed.get("power_values", []))
                invalid_power_frames.extend(parsed.get("invalid_power_frames", []))
        finally:
            self._defer_cache_commit = False
        state_conflict = len(set(state_values)) > 1
        if invalid_state_frames or state_conflict or not state_values:
            self.state = "unknown"
        else:
            self.state = state_values[-1]
        power_conflict = len(set(power_values)) > 1
        power_batch_invalid = bool(invalid_power_frames)
        if power_values and not power_conflict and not power_batch_invalid:
            self.power = power_values[-1]
            self.power_read_at_monotonic = time.perf_counter()
            self.power_read_at_wall = time.time()
            self.power_query_valid = True
            self.power_readback_matches_request = (
                self.power == self.power_requested
                if self.power_requested is not None else None
            )
        else:
            # No valid power, invalid power frame in the batch, or conflicting
            # power over the same query: restore the last conflict-free
            # readback and its timestamps.  Raw invalid frames stay in
            # last_frame_parse for diagnosis.
            self.power = previous_power
            self.power_read_at_monotonic = previous_power_mono
            self.power_read_at_wall = previous_power_wall
            self.power_readback_matches_request = None
        self.last_frame_parse = {
            "scope": "query_all",
            "state_values": list(state_values),
            "invalid_state_frames": list(invalid_state_frames),
            "state_conflict": bool(state_conflict),
            "power_values": list(power_values),
            "invalid_power_frames": list(invalid_power_frames),
            "power_conflict": bool(power_conflict),
            "power_batch_invalid": bool(power_batch_invalid),
            "state_after": self.state,
            "power_after": self.power,
        }
        return {
            "info": self.info,
            "state": self.state,
            "error": self.error,
            # None means this query did not obtain a valid power readback.
            "power": self.power if self.power_query_valid else None,
            "power_valid": bool(self.power_query_valid),
            "power_requested": self.power_requested,
            "power_last_valid": self.power,
            "power_read_at_monotonic": self.power_read_at_monotonic,
            "power_read_at_wall": self.power_read_at_wall,
            "power_conflict": bool(power_conflict),
            "power_batch_invalid": bool(power_batch_invalid),
            "power_matches_request": self.power_readback_matches_request,
            "state_conflict": bool(state_conflict),
            "invalid_state_frame_count": len(invalid_state_frames),
            "invalid_power_frame_count": len(invalid_power_frames),
            "query_errors": list(query_errors),
        }

    def set_power(self, percent: float) -> int:
        """Send a power command; never turn the request into a readback.

        Returns the requested percentage for backward compatibility.  The
        confirmed state is in ``power_query_valid``/``power`` and
        ``last_power_transaction``.  An empty/invalid response leaves the last
        valid readback untouched and marks the request unconfirmed.
        """
        pct = max(0, min(100, int(round(float(percent)))))
        if pct == 0:
            frame = bytes.fromhex("55 AA 01 08 01 00 F6 0D")
        else:
            frame = _frame(CMD_POWER, pct)
        self.power_requested = pct
        self.power_query_valid = False
        self.power_readback_matches_request = None
        start = time.monotonic()
        tx: dict[str, Any] = {
            "requested": pct,
            "command_sent": False,
            "command_errors": [],
            "response_parse": None,
            "readback": None,
            "readback_valid": False,
            "readback_matches_request": None,
        }
        try:
            frames = self._send(frame, wait_s=POWER_COMMAND_WAIT_S)
        except Exception as exc:
            tx["command_errors"].append(str(exc))
            tx["elapsed_s"] = round(time.monotonic() - start, 3)
            self.last_power_transaction = tx
            raise LaserError(f"功率设置命令发送失败: {exc}") from exc
        tx["command_sent"] = True
        parsed = self._evaluate_frames(frames)
        power_values = parsed.get("power_values", [])
        power_conflict = bool(parsed.get("power_conflict"))
        invalid_power_frames = parsed.get("invalid_power_frames", []) or []
        power_batch_invalid = bool(invalid_power_frames)
        tx["response_parse"] = parsed
        tx["frames"] = self._hex_frames(frames)
        tx["invalid_power_frame_count"] = len(invalid_power_frames)
        tx["power_batch_invalid"] = bool(power_batch_invalid)
        if power_values and not power_conflict and not power_batch_invalid:
            self.power = power_values[-1]
            self.power_read_at_monotonic = time.perf_counter()
            self.power_read_at_wall = time.time()
            self.power_query_valid = True
            self.power_readback_matches_request = (self.power == pct)
            tx["readback"] = self.power
            tx["readback_valid"] = True
            tx["readback_matches_request"] = self.power_readback_matches_request
        else:
            if power_batch_invalid:
                tx["readback_rejected_reason"] = "invalid_power_frames"
            elif power_conflict:
                tx["readback_rejected_reason"] = "power_conflict"
            else:
                tx["readback_rejected_reason"] = "no_valid_power_frame"
        tx["power"] = self.power
        tx["power_requested"] = self.power_requested
        tx["power_query_valid"] = self.power_query_valid
        tx["elapsed_s"] = round(time.monotonic() - start, 3)
        self.last_power_transaction = tx
        return pct

    @staticmethod
    def _hex_frames(frames: list[bytes]) -> list[str]:
        return [f.hex(" ") for f in frames]

    def _perform_action(
        self,
        action: str,
        command_frame: bytes,
        target_state: str,
        verify: bool,
    ) -> bool:
        """Send an on/off command and separately verify a fresh stable state.

        The cached ``self.state`` is invalidated before every command and
        before every status query.  With verify=True, success requires
        ``stable_reads_required`` consecutive fresh status reads equal to the
        target.  For laser_off, an unconfirmed state may resend the off command
        up to ``action_attempts`` times (fail-safe).  For laser_on, the ON
        command is sent at most ``on_action_attempts`` (default 1) time; if
        still inconsistent, report unconfirmed and let the upper layer lock
        the task.  Never blindly resend emission commands.  Off is never
        inferred from the previous state or a camera image.  With verify=False
        only the immediate command response is checked for API compatibility;
        the transaction is marked verified=False and stable_state="unknown".
        """
        start = time.monotonic()
        tx: dict[str, Any] = {
            "action": action,
            "target_state": target_state,
            "cache_cleared": True,
            "command_sent": False,
            "command_attempts": 0,
            "command_errors": [],
            "command_responses": [],
            "status_queries": [],
            "last_observed_state": "unknown",
            "stable_state": "unknown",
            "confirmed": False,
            "verified": False,
        }
        with self._lock:
            self.state = "unknown"
            try:
                if not verify:
                    max_attempts = 1
                elif action == "laser_on":
                    max_attempts = self.on_action_attempts
                else:
                    max_attempts = self.action_attempts
                for attempt in range(1, max_attempts + 1):
                    tx["command_attempts"] = attempt
                    self.state = "unknown"
                    try:
                        command_frames = self._send(
                            command_frame, wait_s=ACTION_COMMAND_WAIT_S
                        )
                    except Exception as exc:  # serial open/write/read failure
                        tx["command_errors"].append(
                            {"attempt": attempt, "error": str(exc)}
                        )
                        raise LaserError(f"{action} 命令发送失败: {exc}") from exc
                    tx["command_sent"] = True
                    tx["command_responses"].append({
                        "attempt": attempt,
                        "state_after_command": self.state,
                        "power_after_command": self.power,
                        "frames": self._hex_frames(command_frames),
                        "parse": self.last_frame_parse,
                        "at_s": round(time.monotonic() - start, 3),
                    })
                    if not verify:
                        tx["last_observed_state"] = self.state
                        tx["command_response_matches_target"] = (
                            self.state == target_state
                        )
                        break
                    if self.action_settle_s > 0:
                        time.sleep(self.action_settle_s)
                    consecutive = 0
                    for query in range(1, self.status_queries_per_attempt + 1):
                        # Fresh query only; never let the command response or
                        # an older query stand in for a new readback.
                        self.state = "unknown"
                        try:
                            status_frames = self._send(
                                STATUS_QUERY_FRAME, wait_s=self.status_wait_s
                            )
                        except Exception as exc:
                            tx["status_queries"].append({
                                "attempt": attempt,
                                "query": query,
                                "state": "query_error",
                                "error": str(exc),
                                "at_s": round(time.monotonic() - start, 3),
                            })
                            consecutive = 0
                        else:
                            observed = self.state
                            tx["last_observed_state"] = observed
                            tx["status_queries"].append({
                                "attempt": attempt,
                                "query": query,
                                "state": observed,
                                "power": self.power,
                                "frames": self._hex_frames(status_frames),
                                "parse": self.last_frame_parse,
                                "at_s": round(time.monotonic() - start, 3),
                            })
                            consecutive = (
                                consecutive + 1 if observed == target_state else 0
                            )
                        if consecutive >= self.stable_reads_required:
                            tx["confirmed"] = True
                            tx["stable_state"] = target_state
                            break
                        if self.status_interval_s > 0:
                            time.sleep(self.status_interval_s)
                    if tx["confirmed"]:
                        break
                    if attempt < max_attempts and self.action_retry_interval_s > 0:
                        time.sleep(self.action_retry_interval_s)
                tx["verified"] = bool(verify)
            finally:
                tx["elapsed_s"] = round(time.monotonic() - start, 3)
                tx["final_serial_state"] = self.state
                self.last_transaction = tx
        if verify:
            return bool(tx["confirmed"])
        return bool(tx.get("command_response_matches_target"))

    def laser_on(self, verify: bool = True) -> bool:
        # Invalidates cached state and independently verifies fresh on runs.
        return self._perform_action(
            "laser_on", LASER_ON_FRAME, "on", verify=verify
        )

    def laser_off(self, verify: bool = True) -> bool:
        # Do not accept a stale cached "off" or a dark camera image as off.
        return self._perform_action(
            "laser_off", LASER_OFF_FRAME, "off", verify=verify
        )

    def get_error(self) -> int:
        # ER? 查询故障
        try:
            self._send(b"ER?\r", wait_s=0.4)
        except Exception:
            pass
        return self.error
