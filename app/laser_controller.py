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
        self.power = 0
        self.error = 0
        # A laser_on/off transaction is split into three independent facts:
        # 1) command write success, 2) a fresh stable device state, and
        # 3) (in field tests only) camera optical response.  The controller
        # records (1) and (2) in last_transaction; it never uses a cached state
        # as confirmation and never infers "off" from a dark camera image.
        # ON is sent once per call: if the state remains inconsistent, return
        # unconfirmed and let the upper layer lock the task rather than
        # blindly re-issuing emission commands.  OFF, being fail-safe, may be
        # resent up to action_attempts times to obtain a stable off state.
        self.on_action_attempts = 1
        self.action_attempts = 3
        self.status_queries_per_attempt = 3
        self.stable_reads_required = 2
        self.action_settle_s = 0.2
        self.status_wait_s = 0.35
        self.status_interval_s = 0.12
        self.action_retry_interval_s = 0.2
        self.last_transaction: dict[str, Any] | None = None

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
        # 按 AA 55 起始、0D 结束拆帧
        frames: list[bytes] = []
        i = 0
        while i < len(buf):
            if i + 1 < len(buf) and buf[i] == 0xAA and buf[i + 1] == 0x55:
                j = buf.find(0x0D, i + 2)
                if j < 0:
                    break
                frames.append(bytes(buf[i : j + 1]))
                i = j + 1
            else:
                i += 1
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

    def _update_state(self, frames: list[bytes]) -> None:
        for f in frames:
            if len(f) >= 7 and f[2] == 0x01:
                cmd, data = f[3], f[5]
                if cmd == CMD_LASER:
                    self.state = "on" if data == LASER_ON_DATA else (
                        "off" if data == LASER_OFF_DATA else "unknown"
                    )
                elif cmd == CMD_POWER:
                    self.power = int(data)
                elif cmd == 0x03:
                    self.error = int(data)
            if len(f) > 5 and f[2] == 0x53:  # "SC-5..." 文本
                try:
                    self.info = f[2:-1].decode("ascii", "ignore").strip()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    def query_all(self) -> dict[str, Any]:
        self._send(bytes.fromhex("55 AA 01 06 01 0C EC 0D"))
        self._send(bytes.fromhex("55 AA 01 0A 01 01 F3 0D"))
        self._send(bytes.fromhex("55 AA 01 05 01 01 F8 0D"))
        # CU? 查询功率
        try:
            self._send(b"CU?\r")
        except Exception:
            pass
        return {"info": self.info, "state": self.state, "power": self.power,
                "error": self.error}

    def set_power(self, percent: float) -> int:
        pct = max(0, min(100, int(round(float(percent)))))
        if pct == 0:
            frame = bytes.fromhex("55 AA 01 08 01 00 F6 0D")
        else:
            frame = _frame(CMD_POWER, pct)
        self._send(frame, wait_s=0.25)
        self.power = pct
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
                        command_frames = self._send(command_frame, wait_s=0.6)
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
