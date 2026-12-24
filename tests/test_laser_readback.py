import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from laser_controller import (
    LASER_OFF_FRAME,
    LASER_ON_FRAME,
    STATUS_QUERY_FRAME,
    LaserController,
    LaserError,
)


def make_controller() -> LaserController:
    controller = LaserController()
    # Unit tests do not need real radio/serial delays.
    controller.action_settle_s = 0.0
    controller.status_interval_s = 0.0
    controller.action_retry_interval_s = 0.0
    controller.status_wait_s = 0.0
    return controller


class LaserReadbackTests(unittest.TestCase):
    def test_on_invalidates_cache_and_requires_two_fresh_on_reads(self):
        controller = make_controller()
        controller.state = "off"  # stale cached state from before the command
        reads = iter(["off", "on", "on"])
        calls = []

        def fake_send(frame, wait_s=0.35):
            calls.append(frame)
            if frame == LASER_ON_FRAME:
                controller.state = "off"  # stale command response
            elif frame == STATUS_QUERY_FRAME:
                controller.state = next(reads, "unknown")
            return []

        controller._send = fake_send
        self.assertTrue(controller.laser_on(verify=True))
        tx = controller.last_transaction
        self.assertEqual(tx["action"], "laser_on")
        self.assertTrue(tx["command_sent"])
        self.assertTrue(tx["verified"])
        self.assertTrue(tx["confirmed"])
        self.assertEqual(tx["stable_state"], "on")
        self.assertEqual(tx["command_attempts"], 1)
        self.assertEqual(
            [q["state"] for q in tx["status_queries"]],
            ["off", "on", "on"],
        )
        self.assertEqual(calls[0], LASER_ON_FRAME)

    def test_command_response_alone_is_not_confirmation(self):
        controller = make_controller()
        controller.state = "on"  # old cached on must not confirm either
        controller.action_attempts = 1
        reads = iter(["off", "off", "off"])

        def fake_send(frame, wait_s=0.35):
            if frame == LASER_ON_FRAME:
                controller.state = "on"  # command response says on
            elif frame == STATUS_QUERY_FRAME:
                controller.state = next(reads, "unknown")
            return []

        controller._send = fake_send
        self.assertFalse(controller.laser_on(verify=True))
        tx = controller.last_transaction
        self.assertTrue(tx["command_sent"])
        self.assertFalse(tx["confirmed"])
        self.assertEqual(tx["stable_state"], "unknown")
        self.assertEqual(tx["command_responses"][0]["state_after_command"], "on")

    def test_on_is_not_blindly_resent_when_state_unconfirmed(self):
        controller = make_controller()
        controller.action_attempts = 3  # off retry policy must not apply to ON
        reads = iter(["off", "off", "off", "off", "off", "off"])
        calls = []

        def fake_send(frame, wait_s=0.35):
            calls.append(frame)
            if frame == LASER_ON_FRAME:
                controller.state = "off"
            elif frame == STATUS_QUERY_FRAME:
                controller.state = next(reads, "unknown")
            return []

        controller._send = fake_send
        self.assertFalse(controller.laser_on(verify=True))
        tx = controller.last_transaction
        self.assertEqual(tx["command_attempts"], 1)
        self.assertEqual(len(tx["command_responses"]), 1)
        self.assertEqual(len(tx["status_queries"]), 3)
        self.assertEqual(calls.count(LASER_ON_FRAME), 1)
        self.assertEqual(calls.count(STATUS_QUERY_FRAME), 3)
        self.assertFalse(tx["confirmed"])

    def test_off_resends_command_after_unstable_reads_then_confirms(self):
        controller = make_controller()
        reads = iter(["on", "on", "on", "off", "off"])

        def fake_send(frame, wait_s=0.35):
            if frame == LASER_OFF_FRAME:
                controller.state = "on"  # stale command-response state
            elif frame == STATUS_QUERY_FRAME:
                controller.state = next(reads, "unknown")
            return []

        controller._send = fake_send
        self.assertTrue(controller.laser_off(verify=True))
        tx = controller.last_transaction
        self.assertEqual(tx["command_attempts"], 2)
        self.assertEqual(len(tx["command_responses"]), 2)
        self.assertEqual(
            [q["state"] for q in tx["status_queries"]],
            ["on", "on", "on", "off", "off"],
        )
        self.assertTrue(tx["confirmed"])

    def test_single_off_read_is_not_confirmation(self):
        controller = make_controller()
        controller.action_attempts = 2
        reads = iter(["off", "on", "off", "off", "on", "off"])

        def fake_send(frame, wait_s=0.35):
            if frame == LASER_OFF_FRAME:
                controller.state = "on"
            elif frame == STATUS_QUERY_FRAME:
                controller.state = next(reads, "unknown")
            return []

        controller._send = fake_send
        self.assertFalse(controller.laser_off(verify=True))
        tx = controller.last_transaction
        self.assertEqual(tx["command_attempts"], 2)
        self.assertEqual(len(tx["status_queries"]), 6)
        self.assertFalse(tx["confirmed"])
        self.assertEqual(tx["stable_state"], "unknown")

    def test_command_write_failure_is_recorded_and_raises(self):
        controller = make_controller()
        controller.state = "off"

        def fake_send(frame, wait_s=0.35):
            if frame == LASER_ON_FRAME:
                raise OSError("simulated write failure")
            return []

        controller._send = fake_send
        with self.assertRaises(LaserError):
            controller.laser_on(verify=True)
        tx = controller.last_transaction
        self.assertFalse(tx["command_sent"])
        self.assertEqual(tx["command_attempts"], 1)
        self.assertTrue(tx["command_errors"])
        self.assertFalse(tx["confirmed"])
        self.assertEqual(controller.state, "unknown")

    def test_verify_false_is_command_response_only_and_not_stable(self):
        controller = make_controller()
        calls = []

        def fake_send(frame, wait_s=0.35):
            calls.append(frame)
            if frame == LASER_ON_FRAME:
                controller.state = "on"
            return []

        controller._send = fake_send
        # Legacy fire-and-forget mode still reports command-response match.
        self.assertTrue(controller.laser_on(verify=False))
        tx = controller.last_transaction
        self.assertTrue(tx["command_sent"])
        self.assertFalse(tx["verified"])
        self.assertFalse(tx["confirmed"])
        self.assertEqual(tx["stable_state"], "unknown")
        self.assertEqual(calls, [LASER_ON_FRAME])
        self.assertEqual(tx["status_queries"], [])


if __name__ == "__main__":
    unittest.main()
