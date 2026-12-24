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


def response_frame(cmd: int, data: int) -> bytes:
    frame = bytearray([0xAA, 0x55, 0x01, cmd, 0x01, data, 0x00, 0x0D])
    frame[6] = (0x100 - (sum(frame[2:6]) & 0xFF)) & 0xFF
    return bytes(frame)


class FakePort:
    """Minimal serial-like port for _read_frames tests (no hardware)."""

    is_open = True

    def __init__(self, data: bytes, bytewise: bool = False):
        self.data = bytearray(data)
        self.bytewise = bytewise

    @property
    def in_waiting(self) -> int:
        return len(self.data)

    def read(self, n: int) -> bytes:
        size = 1 if self.bytewise else n
        out = bytes(self.data[:size])
        del self.data[:size]
        return out


def queue_batches(controller: LaserController, batches) -> None:
    it = iter(batches)

    def fake_send(frame, wait_s=0.35):
        batch = next(it, [])
        controller._update_state(batch)
        return batch

    controller._send = fake_send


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

    def test_truncated_state_frame_is_rejected(self):
        controller = make_controller()
        controller.action_attempts = 1
        short = bytes.fromhex("AA 55 01 02 01 B0 0D")

        def fake_send(frame, wait_s=0.35):
            data = [short] if frame == STATUS_QUERY_FRAME else []
            controller._update_state(data)
            return data

        controller._send = fake_send
        self.assertFalse(controller.laser_off(verify=True))
        tx = controller.last_transaction
        self.assertEqual(
            [q["state"] for q in tx["status_queries"]],
            ["unknown", "unknown", "unknown"],
        )
        self.assertTrue(tx["status_queries"][0]["parse"]["invalid_state_frames"])

    def test_conflicting_on_off_frames_are_not_confirmation(self):
        controller = make_controller()
        controller.action_attempts = 1
        conflict = [response_frame(0x02, 0x0B), response_frame(0x02, 0xB0)]

        def fake_send(frame, wait_s=0.35):
            data = conflict if frame == STATUS_QUERY_FRAME else []
            controller._update_state(data)
            return data

        controller._send = fake_send
        self.assertFalse(controller.laser_off(verify=True))
        tx = controller.last_transaction
        self.assertEqual(
            [q["state"] for q in tx["status_queries"]],
            ["unknown", "unknown", "unknown"],
        )
        self.assertTrue(tx["status_queries"][0]["parse"]["state_conflict"])

    def test_set_power_without_response_never_caches_requested_zero(self):
        controller = make_controller()
        controller.power = 80
        controller.power_requested = 80
        controller.power_query_valid = True
        controller._send = lambda *args, **kwargs: []

        self.assertEqual(controller.set_power(0), 0)
        self.assertEqual(controller.power, 80)  # last valid readback retained
        self.assertEqual(controller.power_requested, 0)
        self.assertFalse(controller.power_query_valid)
        tx = controller.last_power_transaction
        self.assertTrue(tx["command_sent"])
        self.assertFalse(tx["readback_valid"])
        self.assertIsNone(tx["readback"])
        self.assertFalse(tx["readback_matches_request"])

        result = controller.query_all()
        self.assertIsNone(result["power"])
        self.assertFalse(result["power_valid"])
        self.assertEqual(result["power_last_valid"], 80)
        self.assertEqual(result["power_requested"], 0)

    def test_set_power_accepts_only_valid_power_frame(self):
        controller = make_controller()
        controller._send = (
            lambda frame, wait_s=0.35: [response_frame(0x08, 50)]
        )
        self.assertEqual(controller.set_power(50), 50)
        self.assertEqual(controller.power, 50)
        self.assertTrue(controller.power_query_valid)
        self.assertTrue(controller.power_readback_matches_request)
        tx = controller.last_power_transaction
        self.assertTrue(tx["readback_valid"])
        self.assertEqual(tx["readback"], 50)
        self.assertIsNotNone(controller.power_read_at_monotonic)
        self.assertIsNotNone(controller.power_read_at_wall)

    def test_set_power_rejects_bad_checksum_power_frame(self):
        controller = make_controller()
        controller.power = 80
        controller.power_query_valid = True
        bad = bytes.fromhex("AA 55 01 08 01 32 00 0D")
        controller._send = lambda frame, wait_s=0.35: [bad]
        self.assertEqual(controller.set_power(50), 50)
        self.assertEqual(controller.power, 80)
        self.assertFalse(controller.power_query_valid)
        self.assertFalse(controller.last_power_transaction["readback_valid"])

    def test_set_power_rejects_mixed_valid_and_corrupt_power_batches(self):
        valid = response_frame(0x08, 0)
        bad = bytes.fromhex("AA 55 01 08 01 50 00 0D")
        for label, batch in (
            ("valid_then_bad", [valid, bad]),
            ("bad_then_valid", [bad, valid]),
        ):
            with self.subTest(order=label):
                controller = make_controller()
                controller.power = 80
                controller.power_requested = 80
                controller.power_query_valid = True
                controller.power_read_at_monotonic = 12.5
                controller.power_read_at_wall = 34.5
                controller._send = lambda frame, wait_s=0.35, b=batch: b
                self.assertEqual(controller.set_power(0), 0)
                self.assertEqual(controller.power, 80)  # previous valid retained
                self.assertEqual(controller.power_requested, 0)
                self.assertFalse(controller.power_query_valid)
                self.assertEqual(controller.power_read_at_monotonic, 12.5)
                self.assertEqual(controller.power_read_at_wall, 34.5)
                tx = controller.last_power_transaction
                self.assertFalse(tx["readback_valid"])
                self.assertIsNone(tx["readback"])
                self.assertFalse(tx["readback_matches_request"])
                self.assertEqual(tx["invalid_power_frame_count"], 1)
                self.assertTrue(tx["power_batch_invalid"])
                self.assertEqual(tx["readback_rejected_reason"], "invalid_power_frames")
                self.assertEqual(len(tx["response_parse"]["invalid_power_frames"]), 1)
                self.assertEqual(tx["response_parse"]["power_values"], [0])
                self.assertTrue(controller.last_frame_parse["power_batch_invalid"])
                self.assertEqual(
                    len(controller.last_frame_parse["invalid_power_frames"]), 1
                )

    def test_set_power_accepts_pure_valid_power_batch_control(self):
        controller = make_controller()
        controller.power = 80
        controller.power_query_valid = True
        controller._send = lambda frame, wait_s=0.35: [response_frame(0x08, 0)]
        self.assertEqual(controller.set_power(0), 0)
        self.assertEqual(controller.power, 0)
        self.assertTrue(controller.power_query_valid)
        tx = controller.last_power_transaction
        self.assertTrue(tx["readback_valid"])
        self.assertEqual(tx["readback"], 0)
        self.assertTrue(tx["readback_matches_request"])
        self.assertEqual(tx["invalid_power_frame_count"], 0)
        self.assertFalse(tx["power_batch_invalid"])
        self.assertFalse(tx["response_parse"]["invalid_power_frames"])

    def test_query_all_rejects_mixed_valid_and_corrupt_power_batches(self):
        valid = response_frame(0x08, 0)
        bad = bytes.fromhex("AA 55 01 08 01 50 00 0D")
        for label, batch in (
            ("valid_then_bad", [valid, bad]),
            ("bad_then_valid", [bad, valid]),
        ):
            with self.subTest(order=label):
                controller = make_controller()
                controller.power = 80
                controller.power_requested = 80
                controller.power_query_valid = True
                controller.power_read_at_monotonic = 12.5
                controller.power_read_at_wall = 34.5
                queue_batches(controller, [batch, [], [], []])
                result = controller.query_all()
                self.assertFalse(result["power_valid"])
                self.assertIsNone(result["power"])
                self.assertEqual(result["power_last_valid"], 80)
                self.assertEqual(result["invalid_power_frame_count"], 1)
                self.assertTrue(result["power_batch_invalid"])
                self.assertFalse(result["power_conflict"])
                self.assertEqual(controller.power, 80)
                self.assertFalse(controller.power_query_valid)
                self.assertEqual(controller.power_read_at_monotonic, 12.5)
                self.assertIsNone(controller.power_readback_matches_request)
                self.assertEqual(
                    len(controller.last_frame_parse["invalid_power_frames"]), 1
                )
                self.assertTrue(controller.last_frame_parse["power_batch_invalid"])

    def test_query_all_pure_valid_power_batch_control(self):
        controller = make_controller()
        controller.power_requested = 0
        queue_batches(controller, [[response_frame(0x08, 0)], [], [], []])
        result = controller.query_all()
        self.assertTrue(result["power_valid"])
        self.assertEqual(result["power"], 0)
        self.assertEqual(result["invalid_power_frame_count"], 0)
        self.assertFalse(result["power_batch_invalid"])
        self.assertTrue(controller.power_query_valid)

    def test_query_all_cross_batch_conflict_restores_last_power(self):
        controller = make_controller()
        queue_batches(controller, [[response_frame(0x08, 80)]])
        self.assertEqual(controller.set_power(80), 80)
        self.assertTrue(controller.power_query_valid)
        self.assertTrue(controller.power_readback_matches_request)
        last_power = controller.power
        last_mono = controller.power_read_at_monotonic
        last_wall = controller.power_read_at_wall

        # All four batches empty: no valid power and no residual match flag.
        queue_batches(controller, [[], [], [], []])
        empty = controller.query_all()
        self.assertIsNone(empty["power"])
        self.assertFalse(empty["power_valid"])
        self.assertIsNone(controller.power_readback_matches_request)
        self.assertEqual(controller.power, last_power)
        self.assertEqual(controller.power_read_at_monotonic, last_mono)
        self.assertEqual(controller.power_read_at_wall, last_wall)

        # Cross-batch on/50 then off/0: both state and power conflict.
        queue_batches(controller, [
            [response_frame(0x02, 0x0B), response_frame(0x08, 50)],
            [response_frame(0x02, 0xB0), response_frame(0x08, 0)],
            [],
            [],
        ])
        cross = controller.query_all()
        self.assertEqual(cross["state"], "unknown")
        self.assertTrue(cross["state_conflict"])
        self.assertTrue(cross["power_conflict"])
        self.assertIsNone(cross["power"])
        self.assertEqual(cross["power_last_valid"], 80)
        self.assertIsNone(controller.power_readback_matches_request)
        self.assertEqual(controller.power, 80)
        self.assertEqual(controller.power_read_at_monotonic, last_mono)
        self.assertEqual(controller.power_read_at_wall, last_wall)
        self.assertEqual(
            [v for v in controller.last_frame_parse["state_values"]],
            ["on", "off"],
        )

    def test_power_value_outside_0_100_is_invalid(self):
        controller = make_controller()
        queue_batches(controller, [[response_frame(0x08, 255)]])
        self.assertEqual(controller.set_power(0), 0)
        self.assertIsNone(controller.power)
        self.assertFalse(controller.power_query_valid)
        self.assertIsNone(controller.power_readback_matches_request)
        self.assertFalse(controller.last_power_transaction["readback_valid"])
        self.assertIn(
            "ff", " ".join(controller.last_frame_parse["invalid_power_frames"]).lower()
        )

    def test_read_frames_keeps_valid_13_percent_frame_with_data_0d(self):
        controller = make_controller()
        controller._ser = FakePort(response_frame(0x08, 13))
        frames = controller._read_frames(0.03)
        self.assertEqual(len(frames), 1)
        self.assertEqual(len(frames[0]), 8)
        self.assertTrue(LaserController._valid_response_frame(frames[0]))
        parsed = controller._evaluate_frames(frames)
        self.assertEqual(parsed["power_values"], [13])

    def test_read_frames_bytewise_noise_sticky_and_resync(self):
        on = response_frame(0x02, 0x0B)
        p13 = response_frame(0x08, 13)
        p50 = response_frame(0x08, 50)

        # Byte-by-byte delivery of a 0D-containing valid frame.
        controller = make_controller()
        controller._ser = FakePort(p13, bytewise=True)
        frames = controller._read_frames(0.05)
        self.assertEqual(frames, [p13])

        # Leading noise and two sticky frames.
        controller = make_controller()
        controller._ser = FakePort(b"\x00\xFF" + on + b"noise" + p50)
        frames = controller._read_frames(0.05)
        self.assertEqual(frames, [on, p50])

        # Truncated frame immediately followed by a complete frame.
        truncated = bytes.fromhex("AA 55 01 02 01 B0 0D")
        controller = make_controller()
        controller._ser = FakePort(truncated + p13)
        frames = controller._read_frames(0.05)
        self.assertEqual(frames, [p13])



if __name__ == "__main__":
    unittest.main()
