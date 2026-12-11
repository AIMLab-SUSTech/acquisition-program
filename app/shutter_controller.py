"""大恒 GCI-73M 电子定时器/快门 RS232 控制。

厂家 COM 协议（19200, 8N1）单字节命令：
    0x0A  三路全关
    0x8A  开快门 I
    0x4A  开快门 II
    0x2A  开快门 III
    0xCA  I+II
    0x6A  II+III
    0xAA  I+III
    0xEA  三路全开

USB 口是 CH375，不是本模块；本模块只走 USB-RS232 的 COM 口。
"""

from __future__ import annotations

import threading

import serial
from serial.tools import list_ports

BAUD = 19200

CMD_CLOSE_ALL = 0x0A
CMD_OPEN_ALL = 0xEA
CMD_OPEN = {1: 0x8A, 2: 0x4A, 3: 0x2A}


class ShutterError(RuntimeError):
    pass


class ShutterController:
    def __init__(self) -> None:
        self._ser: serial.Serial | None = None
        self._lock = threading.RLock()
        self.port = ""
        self.state = 0  # bit7=I, bit6=II, bit5=III

    @staticmethod
    def ports() -> list[str]:
        return [p.device for p in list_ports.comports()]

    @property
    def connected(self) -> bool:
        return bool(self._ser and self._ser.is_open)

    def connect(self, port: str) -> None:
        self.close()
        try:
            self._ser = serial.Serial(
                port, BAUD, timeout=0.2, write_timeout=0.5
            )
        except Exception as exc:
            raise ShutterError(f"打开 {port} 失败: {exc}") from exc
        self.port = port
        self._ser.reset_input_buffer()
        self._ser.reset_output_buffer()
        # 上电/连接后先执行全关，避免上次遗留打开状态
        self.close_all()

    def close(self) -> None:
        with self._lock:
            if self._ser:
                try:
                    self._ser.close()
                except Exception:
                    pass
            self._ser = None
            self.port = ""

    def _send(self, value: int) -> None:
        with self._lock:
            if not self.connected:
                raise ShutterError("快门串口未连接")
            try:
                self._ser.write(bytes([value & 0xFF]))
                self._ser.flush()
            except Exception as exc:
                raise ShutterError(f"串口写入失败: {exc}") from exc
        self.state = value & 0xEA

    def close_all(self) -> None:
        self._send(CMD_CLOSE_ALL)

    def open_all(self) -> None:
        self._send(CMD_OPEN_ALL)

    def open_channel(self, channel: int) -> None:
        if channel not in CMD_OPEN:
            raise ValueError("channel 必须是 1/2/3")
        self._send(CMD_OPEN[channel])

    def state_text(self) -> str:
        opened = [
            name for bit, name in ((0x80, "I"), (0x40, "II"), (0x20, "III"))
            if self.state & bit
        ]
        if not opened:
            return "全关"
        return "打开: " + ", ".join(opened)
