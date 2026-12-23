import csv
import json
import tempfile
import unittest
from pathlib import Path

from sync.pipeline import write_sync_outputs


def make_frames(n=3, hz=40_000_000, period_ticks=469_000, drop=None):
    ticks = 1000
    frames = []
    for i in range(n):
        if drop and i == drop:
            ticks += period_ticks  # missing frame, interval doubles
        frames.append({
            "frame_index": i,
            "saved_index": i,
            "filename": f"scan_{i:03d}.tif",
            "camera_timestamp_ticks": ticks,
            "camera_timestamp_frequency": hz,
            "host_perf_counter_ns": 1_000_000_000 + i * 12_000_000,
            "exposure_time_actual_s": 0.000397,
            "valid": True,
            "segment": "pvt",
        })
        ticks += period_ticks
    return frames


def make_latches(n=3):
    return [{
        "latch_index": i, "raw_x": i * 0.5, "raw_y": i * 1.0,
        "units": "mm", "edge_state": "start", "valid": True,
    } for i in range(n)]


class SyncPipelineTests(unittest.TestCase):
    def test_legacy_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "sync"
            r = write_sync_outputs(out, mode="legacy", config={}, frames=make_frames())
            self.assertEqual(r["files"], [])
            self.assertFalse(out.exists())

    def test_camera_timestamp_csv_and_gap_flag(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            frames = make_frames(4, drop=2)
            frames[0]["nominal_frame_period_s"] = 0.011725
            r = write_sync_outputs(
                out, mode="camera_timestamp", config={"mode": "camera"},
                frames=frames, nominal_frame_period_s=0.011725,
            )
            self.assertEqual(r["camera_frames_total"], 4)
            self.assertGreaterEqual(r["camera_gap_flags"], 1)
            rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["camera_timestamp_ticks"], "1000")
            self.assertNotEqual(rows[2]["dropped_frame_flag"], "False")
            self.assertEqual(rows[0]["frame_time_rel_s"], "0.0")

    def test_equal_counts_without_anchors_never_pairs(self):
        with tempfile.TemporaryDirectory() as d:
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(), latches=make_latches(),
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertFalse(r["frame_latch_count_match"] is False)
            self.assertIn("no_pairing_anchor_evidence", r["errors"])
            self.assertTrue((Path(d) / "camera_frames.csv").exists())
            self.assertTrue((Path(d) / "xps_external_latch.csv").exists())

    def test_offset_anchors_and_missing_latch(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(4)
            latches = make_latches(4)
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "test"},
                {"frame_index": 3, "latch_index": 3, "kind": "end", "evidence": "test"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 4)
            self.assertEqual(r["errors"], [])

            latches2 = [l for l in make_latches(4) if l["latch_index"] != 2]
            r2 = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches2,
                anchors=[anchors[0], anchors[1]],
            )
            self.assertLess(r2["paired_frames"], 4)
            self.assertIn("frame_latch_count_mismatch", r2["errors"])
            rows = list(csv.DictReader((Path(d) / "frame_position_map.csv").open(encoding="utf-8")))
            row2 = next(x for x in rows if x["frame_index"] == "2")
            self.assertEqual(row2["match_valid"], "False")
            self.assertEqual(row2["reason"], "missing_latch")

    def test_motion_uncalibrated_leaves_center_blank(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            latches = make_latches(3)
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start"},
                {"frame_index": 2, "latch_index": 2, "kind": "end"},
            ]
            vel = {i: {"vx": 10.0, "vy": 0.0, "uniform": True} for i in range(3)}
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
                velocity_by_frame=vel,
            )
            self.assertEqual(r["motion_estimates_valid"], 0)
            rows = list(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["center_x_mm"], "")
            self.assertEqual(rows[0]["motion_valid"], "False")

    def test_motion_calibrated_start_edge(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            latches = make_latches(3)
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start"},
                {"frame_index": 2, "latch_index": 2, "kind": "end"},
            ]
            vel = {i: {"vx": 10.0, "vy": 0.0, "uniform": True} for i in range(3)}
            cal = {
                "calibrated": True, "edge_known": True, "edge": "start",
                "latency_s": 0.001, "x_scale_to_mm": 1.0,
                "y_scale_to_mm": 1.0, "units_confirmed": True,
            }
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
                calibration=cal, velocity_by_frame=vel,
            )
            self.assertEqual(r["motion_estimates_valid"], 3)
            rows = list(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            self.assertAlmostEqual(float(rows[0]["center_x_mm"]), 10.0 * (0.000397 / 2 + 0.001))
            self.assertAlmostEqual(float(rows[0]["end_x_mm"]), 10.0 * (0.000397 + 0.001))

    def test_missing_first_frame_index_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)[1:]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp", config={}, frames=frames
            )
            self.assertEqual(r["camera_frames_total"], 2)
            self.assertGreaterEqual(r["camera_gap_flags"], 1)
            rows = list(csv.DictReader((Path(d) / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["frame_index"], "1")
            self.assertIn("frame_index_gap", rows[0]["status"])
            self.assertEqual(rows[0]["frame_valid"], "False")

    def test_write_failure_propagates(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "sync"
            out.mkdir()
            (out / "camera_frames.csv").mkdir()  # force IsADirectoryError
            with self.assertRaises(OSError):
                write_sync_outputs(
                    out, mode="camera_timestamp", config={}, frames=make_frames()
                )


if __name__ == "__main__":
    unittest.main()
