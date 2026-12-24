import sys
import types
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from main import LogicWindow
from laser_controller import LaserController


class DummyLabel:
    def __init__(self):
        self.text = ""

    def setText(self, value):
        self.text = value


class DummyLaser:
    def __init__(self, power_fails=False, off_result=True, off_raises=False):
        self.power_fails = power_fails
        self.off_result = off_result
        self.off_raises = off_raises
        self.calls = []

    def set_power(self, percent):
        self.calls.append(("set_power", percent))
        if self.power_fails:
            raise TimeoutError("simulated set_power timeout")
        return percent

    def laser_off(self):
        self.calls.append(("laser_off",))
        if self.off_raises:
            raise TimeoutError("simulated laser_off timeout")
        return self.off_result


class DummyWindow:
    def __init__(self, laser):
        self.laser = laser
        self.lbl_laser_status = DummyLabel()
        self.events = []

    def _laser_status_text(self):
        return "laser-state"

    def log_error(self, message):
        self.events.append(("error", message))

    def log_warning(self, message):
        self.events.append(("warning", message))

    def log_success(self, message):
        self.events.append(("success", message))


class LaserOffStatusTests(unittest.TestCase):
    def test_power_zero_exception_still_calls_laser_off_and_warns(self):
        laser = DummyLaser(power_fails=True, off_result=True)
        window = DummyWindow(laser)
        result = LogicWindow.laser_off(window)
        self.assertTrue(result)
        self.assertIn(("set_power", 0), laser.calls)
        self.assertIn(("laser_off",), laser.calls)
        self.assertFalse(any(kind == "success" for kind, _ in window.events))
        self.assertTrue(any(kind == "warning" for kind, _ in window.events))

    def test_unconfirmed_off_never_logs_success_and_returns_false(self):
        for kwargs in ({"off_result": False}, {"off_raises": True}):
            laser = DummyLaser(**kwargs)
            window = DummyWindow(laser)
            result = LogicWindow.laser_off(window)
            self.assertFalse(result)
            self.assertIn(("laser_off",), laser.calls)
            self.assertFalse(any(kind == "success" for kind, _ in window.events))
            self.assertTrue(any(kind == "error" for kind, _ in window.events))

    def test_no_laser_returns_false(self):
        window = DummyWindow(None)
        self.assertFalse(LogicWindow.laser_off(window))

    def test_ui_shows_unconfirmed_power_instead_of_requested_value(self):
        fake_laser = types.SimpleNamespace(
            info="SC-5",
            state="on",
            error=0,
            power=80,
            power_query_valid=False,
            power_requested=0,
        )
        fake_window = types.SimpleNamespace(laser=fake_laser)
        text = LogicWindow._laser_status_text(fake_window)
        self.assertIn("未确认", text)
        self.assertIn("请求 0%", text)
        self.assertIn("上次有效回读 80%", text)

    def test_driver_does_not_accept_stale_off_state(self):
        controller = LaserController()
        controller.state = "off"
        controller.action_settle_s = 0.0
        controller.status_interval_s = 0.0
        controller.action_retry_interval_s = 0.0
        controller.status_wait_s = 0.0
        calls = []

        def fake_send(frame, wait_s=0.35):
            calls.append(frame)
            return []

        controller._send = fake_send
        self.assertFalse(controller.laser_off(verify=True))
        self.assertEqual(controller.state, "unknown")
        self.assertEqual(len(calls), 12)  # 3 command sends + 3x3 status queries
        tx = controller.last_transaction
        self.assertTrue(tx["command_sent"])
        self.assertEqual(tx["command_attempts"], 3)
        self.assertFalse(tx["confirmed"])
        self.assertEqual(tx["stable_state"], "unknown")
        self.assertEqual(tx["action"], "laser_off")


if __name__ == "__main__":
    unittest.main()

