import csv
import json
import tempfile
import unittest
from pathlib import Path

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sync.pipeline import write_sync_outputs

RAW64 = (1 << 63) + 12345


def make_frames(n=3, hz=40_000_000, period_ticks=469_000, drop=None, valid=True):
    ticks = 1000
    frames = []
    for i in range(n):
        if drop and i == drop:
            ticks += period_ticks  # one missing frame in the tick stream
        frames.append({
            "frame_index": i,
            "saved_index": i,
            "filename": f"scan_{i:03d}.tif",
            "camera_timestamp_ticks": RAW64 + ticks,
            "camera_timestamp_frequency": hz,
            "host_perf_counter_ns": 1_000_000_000 + i * 12_000_000,
            "exposure_time_actual_s": 0.000397,
            "valid": valid,
            "segment": "pvt",
        })
        ticks += period_ticks
    return frames


def make_latches(n=3, edge="start"):
    return [{
        "latch_index": i, "raw_x": i * 0.5, "raw_y": i * 1.0,
        "units": "mm", "edge_state": edge, "valid": True,
    } for i in range(n)]


def anchors_for(last):
    return [
        {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "synthetic start marker"},
        {"frame_index": last, "latch_index": last, "kind": "end", "evidence": "synthetic end marker"},
    ]


def make_cal(**over):
    cal = {
        "calibrated": True,
        "edge_known": True,
        "edge": "start",
        "latency_s": 0.001,
        "x_scale_to_mm": 1.0,
        "y_scale_to_mm": 1.0,
        "x_direction": 1.0,
        "y_direction": 1.0,
        "x_offset_mm": 0.0,
        "y_offset_mm": 0.0,
        "units_confirmed": True,
    }
    cal.update(over)
    return cal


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
            r = write_sync_outputs(
                out, mode="camera_timestamp", config={"mode": "camera"},
                frames=frames, nominal_frame_period_s=0.011725,
            )
            self.assertEqual(r["camera_frames_total"], 4)
            self.assertGreaterEqual(r["camera_gap_flags"], 1)
            rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["camera_timestamp_ticks"], str(RAW64 + 1000))
            self.assertNotEqual(rows[2]["dropped_frame_flag"], "False")
            self.assertEqual(rows[0]["frame_time_rel_s"], "0.0")

    def test_equal_counts_without_anchors_never_pairs(self):
        with tempfile.TemporaryDirectory() as d:
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(), latches=make_latches(),
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("no_pairing_anchor_evidence", r["errors"])
            self.assertTrue((Path(d) / "camera_frames.csv").exists())
            self.assertTrue((Path(d) / "xps_external_latch.csv").exists())

    def test_anchored_but_unknown_edge_stays_unpaired(self):
        with tempfile.TemporaryDirectory() as d:
            latches = make_latches(3, edge="unknown")
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=latches, anchors=anchors_for(2),
                calibration=make_cal(), velocity_by_frame={
                    i: {"vx": 0, "vy": 50, "uniform": True} for i in range(3)
                },
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertEqual(r["motion_estimates_valid"], 0)
            self.assertIn("edge_unknown:3", r["errors"])

    def test_true_positive_three_frames_three_latches(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            latches = make_latches(3, edge="start")
            vel = {i: {"vx": 0.0, "vy": 50.0, "uniform": True} for i in range(3)}
            cal = make_cal(edge="start", latency_s=0.000010)
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors_for(2),
                calibration=cal, velocity_by_frame=vel,
            )
            self.assertEqual(r["paired_frames"], 3)
            self.assertEqual(r["motion_estimates_valid"], 3)
            self.assertEqual(r["errors"], [])
            self.assertEqual(r["conclusion"], "paired_with_anchor_evidence")
            rows = list(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            row = rows[0]
            # p at latch = raw (0,0) * scale * direction + offset.
            # start-edge delay 10us >0: latch is after start -> start=p-v*latency
            self.assertAlmostEqual(float(row["start_y_mm"]), -50.0 * 0.000010)
            self.assertAlmostEqual(float(row["end_y_mm"]), -50.0 * 0.000010 + 50.0 * 0.000397)
            self.assertAlmostEqual(
                float(row["end_y_mm"]) - float(row["start_y_mm"]), 50.0 * 0.000397
            )
            self.assertAlmostEqual(float(row["center_y_mm"]),
                                   (float(row["start_y_mm"]) + float(row["end_y_mm"])) / 2)

    def test_fake_anchor_endpoints_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            anchors = [
                {"frame_index": 100, "latch_index": 100, "kind": "start", "evidence": "fake"},
                {"frame_index": 101, "latch_index": 101, "kind": "end", "evidence": "fake"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3), anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertTrue(any("anchor_frame_missing:100" in e for e in r["errors"]))
            self.assertTrue(any("anchor_latch_missing:100" in e for e in r["errors"]))

    def test_duplicate_anchor_start_end_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            anchors = [
                {"frame_index": 1, "latch_index": 1, "kind": "start", "evidence": "dup"},
                {"frame_index": 1, "latch_index": 1, "kind": "end", "evidence": "dup"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3), anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("duplicate_anchor_frame:1", r["errors"])
            self.assertIn("duplicate_anchor_latch:1", r["errors"])
            self.assertIn("start_anchor_not_at_scope_start", r["errors"])
            self.assertIn("end_anchor_not_at_scope_end", r["errors"])

    def test_labels_alone_or_missing_evidence_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            # labels at interior indices (1,2) of a 4-row scope are not endpoints.
            anchors = [
                {"frame_index": 1, "latch_index": 1, "kind": "start", "evidence": "x"},
                {"frame_index": 2, "latch_index": 2, "kind": "end", "evidence": "x"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(4), latches=make_latches(4), anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("start_anchor_not_at_scope_start", r["errors"])
            self.assertIn("end_anchor_not_at_scope_end", r["errors"])
            # Missing evidence must fail even at true endpoints.
            anchors2 = [
                {"frame_index": 0, "latch_index": 0, "kind": "start"},
                {"frame_index": 2, "latch_index": 2, "kind": "end"},
            ]
            r2 = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3), anchors=anchors2,
            )
            self.assertEqual(r2["paired_frames"], 0)
            self.assertTrue(any("anchor_missing_evidence" in e for e in r2["errors"]))

    def test_invalid_anchor_existence_and_mismatched_indices(self):
        with tempfile.TemporaryDirectory() as d:
            anchors = [
                {"frame_index": 0, "latch_index": 2, "kind": "start", "evidence": "off"},
                {"frame_index": 2, "latch_index": 2, "kind": "end", "evidence": "ok"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3), anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("start_anchor_not_at_scope_start", r["errors"])
            self.assertIn("inconsistent_anchor_offset", r["errors"])

    def test_offset_anchors_and_missing_latch_stops_trust_until_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(4)
            latches = make_latches(4)
            anchors = anchors_for(3)
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 4)
            self.assertEqual(r["errors"], [])
            # Missing latch at 2: that row invalid; end anchor at 3 restores trust at row 3.
            latches2 = [l for l in latches if l["latch_index"] != 2]
            # scope is explicit here because latch range now 0..3 is not full contiguous
            scope = {"frame_start_index": 0, "frame_end_index": 3,
                     "latch_start_index": 0, "latch_end_index": 3,
                     "exclusion_evidence": "test drops latch 2"}
            r2 = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches2, anchors=anchors,
                pairing_scope=scope,
            )
            self.assertIn("frame_latch_count_mismatch", r2["errors"])
            rows = list(csv.DictReader((Path(d) / "frame_position_map.csv").open(encoding="utf-8")))
            row2 = next(x for x in rows if x["frame_index"] == "2")
            self.assertEqual(row2["match_valid"], "False")
            self.assertEqual(row2["reason"], "missing_latch")

    def test_anomaly_interval_untrusted_until_internal_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(5)
            latches = make_latches(5)
            latches[1]["valid"] = False  # anomaly at latch 1
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "start"},
                {"frame_index": 3, "latch_index": 3, "kind": "anchor", "evidence": "independent middle marker"},
                {"frame_index": 4, "latch_index": 4, "kind": "end", "evidence": "end"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
            )
            rows = list(csv.DictReader((Path(d) / "frame_position_map.csv").open(encoding="utf-8")))
            valid = [x["frame_index"] for x in rows if x["match_valid"] == "True"]
            self.assertEqual(valid, ["0", "3", "4"])
            self.assertEqual(rows[1]["reason"], "latch_invalid")
            self.assertEqual(rows[2]["reason"], "untrusted_after_previous_anomaly")
            self.assertEqual(r["paired_frames"], 3)

    def test_missing_frame_gap_untrusted_until_end_anchor(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(4)
            # remove frame 1; start/end anchors only (no resync anchor at 2)
            frames2 = [frames[0], frames[2], frames[3]]
            latches = make_latches(4)
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "start"},
                {"frame_index": 3, "latch_index": 3, "kind": "end", "evidence": "end"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames2, latches=latches, anchors=anchors,
            )
            rows = list(csv.DictReader((Path(d) / "frame_position_map.csv").open(encoding="utf-8")))
            valid = [x["frame_index"] for x in rows if x["match_valid"] == "True"]
            self.assertEqual(valid, ["0", "3"])
            self.assertEqual(rows[1]["match_valid"], "False")
            self.assertEqual(rows[1]["reason"], "camera_frame_invalid")
            self.assertEqual(r["paired_frames"], 2)

    def test_equal_count_but_middle_swap_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            latches = make_latches(3)
            latches[1], latches[2] = latches[2], latches[1]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=latches, anchors=anchors_for(2),
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("latch_index_order_or_uniqueness_invalid", r["errors"])

    def test_explicit_scope_excludes_warmup_with_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(5)
            latches = make_latches(5)
            # anchors for only frames/latches 1..3; 0 and 4 explicitly excluded
            scope = {"frame_start_index": 1, "frame_end_index": 3,
                     "latch_start_index": 1, "latch_end_index": 3,
                     "exclusion_evidence": "synthetic: frame0/latch0 warm-up; frame4/latch4 post-roll"}
            anchors = [
                {"frame_index": 1, "latch_index": 1, "kind": "start", "evidence": "marker 1"},
                {"frame_index": 3, "latch_index": 3, "kind": "end", "evidence": "marker 3"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors, pairing_scope=scope,
            )
            self.assertEqual(r["paired_frames"], 3)
            rows = list(csv.DictReader((Path(d) / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertEqual({x["frame_index"]: x["reason"] for x in rows if x["frame_index"] in {"0", "4"}},
                             {"0": "outside_pairing_scope", "4": "outside_pairing_scope"})

    def test_scope_without_evidence_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            scope = {"frame_start_index": 1, "frame_end_index": 2,
                     "latch_start_index": 1, "latch_end_index": 2}
            anchors = [
                {"frame_index": 1, "latch_index": 1, "kind": "start", "evidence": "x"},
                {"frame_index": 2, "latch_index": 2, "kind": "end", "evidence": "x"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3),
                anchors=anchors, pairing_scope=scope,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn("pairing_scope_exclusion_evidence_missing", r["errors"])

    def test_motion_uncalibrated_leaves_center_blank(self):
        with tempfile.TemporaryDirectory() as d:
            vel = {i: {"vx": 10.0, "vy": 0.0, "uniform": True} for i in range(3)}
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=make_frames(3), latches=make_latches(3),
                anchors=anchors_for(2), velocity_by_frame=vel,
            )
            self.assertEqual(r["motion_estimates_valid"], 0)
            row = next(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            self.assertEqual(row["center_x_mm"], "")
            self.assertEqual(row["motion_valid"], "False")
            self.assertTrue(row["reason"])

    def test_motion_calibrated_start_edge_nonzero_latency(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            latches = make_latches(3)
            vel = {i: {"vx": 10.0, "vy": 0.0, "uniform": True} for i in range(3)}
            cal = make_cal(edge="start", latency_s=0.001)
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors_for(2),
                calibration=cal, velocity_by_frame=vel,
            )
            self.assertEqual(r["motion_estimates_valid"], 3)
            rows = list(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            row = rows[0]
            exp = 0.000397
            # start-edge: t0=-latency; p=0; start=-v*latency
            self.assertAlmostEqual(float(row["start_x_mm"]), -10.0 * 0.001)
            self.assertAlmostEqual(float(row["center_x_mm"]), -10.0 * 0.001 + 10.0 * exp / 2)
            self.assertAlmostEqual(float(row["end_x_mm"]), -10.0 * 0.001 + 10.0 * exp)
            self.assertAlmostEqual(float(row["end_x_mm"]) - float(row["start_x_mm"]), 10.0 * exp)
            self.assertAlmostEqual(float(row["displacement_x_mm"]), 10.0 * exp)

    def test_motion_end_edge_and_reverse_velocity(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            latches = make_latches(3)
            # reverse direction with Y start edge, zero latency explicitly
            vel = {i: {"vx": 0.0, "vy": -50.0, "uniform": True} for i in range(3)}
            cal = make_cal(edge="end", latency_s=0.0, x_direction=-1.0, y_direction=1.0)
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors_for(2),
                calibration=cal, velocity_by_frame=vel,
            )
            self.assertEqual(r["motion_estimates_valid"], 3)
            rows = list(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
            row = rows[0]
            exp = 0.000397
            # p_y=0.0; end-edge t0=-T; start=p-v*T = 0 - (-50)*T = +50T
            self.assertAlmostEqual(float(row["start_y_mm"]), 50.0 * exp)
            self.assertAlmostEqual(float(row["end_y_mm"]), 0.0)
            self.assertAlmostEqual(float(row["end_y_mm"]) - float(row["start_y_mm"]), -50.0 * exp)
            self.assertAlmostEqual(float(row["center_y_mm"]), 50.0 * exp / 2)

    def test_motion_zero_and_nonzero_latency_both_edges(self):
        exp = 0.000397
        v = 50.0
        cases = [
            ("start", 0.0, "start"),
            ("end", 0.000007, "end"),
            ("start", 0.000010, "start"),
            ("end", 0.0, "end"),
        ]
        for label, latency, edge in cases:
            with self.subTest(label=f"{edge} latency={latency}"), tempfile.TemporaryDirectory() as d:
                cal = make_cal(edge=edge, latency_s=latency)
                vel = {i: {"vx": 0.0, "vy": v, "uniform": True} for i in range(3)}
                r = write_sync_outputs(
                    Path(d), mode="camera_timestamp_xps_latch", config={},
                    frames=make_frames(3), latches=make_latches(3),
                    anchors=anchors_for(2), calibration=cal, velocity_by_frame=vel,
                )
                self.assertEqual(r["motion_estimates_valid"], 3)
                row = next(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
                sy, ey = float(row["start_y_mm"]), float(row["end_y_mm"])
                cy = float(row["center_y_mm"])
                # p_y = 0 for frame 0. Both edges: end-start = v*T exactly.
                self.assertAlmostEqual(ey - sy, v * exp, places=12)
                self.assertAlmostEqual(cy, (sy + ey) / 2.0, places=12)
                self.assertAlmostEqual(float(row["displacement_y_mm"]), v * exp, places=12)
                if edge == "start":
                    self.assertAlmostEqual(sy, -v * latency, places=12)
                else:
                    self.assertAlmostEqual(ey, -v * latency, places=12)

    def test_motion_requires_each_required_calibration_and_velocity_field(self):
        base_cal = make_cal(edge="start", latency_s=0.001)
        base_vel = {i: {"vx": 0.0, "vy": 50.0, "uniform": True} for i in range(3)}
        cases = []
        for key in ("latency_s", "x_scale_to_mm", "y_scale_to_mm", "x_direction",
                    "y_direction", "x_offset_mm", "y_offset_mm"):
            c = dict(base_cal)
            c.pop(key)
            cases.append((f"missing {key}", c, base_vel))
        cases.append(("units false", make_cal(units_confirmed=False), base_vel))
        cases.append(("calibrated false", make_cal(calibrated=False), base_vel))
        cases.append(("edge unknown", make_cal(edge_known=False), base_vel))
        cases.append(("latency None", make_cal(latency_s=None), base_vel))
        cases.append(("latency nan", make_cal(latency_s=float("nan")), base_vel))
        cases.append(("velocity missing vy", base_cal, {i: {"vx": 0.0, "uniform": True} for i in range(3)}))
        cases.append(("velocity missing vx", base_cal, {i: {"vy": 50.0, "uniform": True} for i in range(3)}))
        cases.append(("velocity nan", base_cal, {i: {"vx": float("nan"), "vy": 50.0, "uniform": True} for i in range(3)}))
        cases.append(("nonuniform", base_cal, {i: {"vx": 0.0, "vy": 50.0, "uniform": False} for i in range(3)}))
        for label, cal, vel in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as d:
                r = write_sync_outputs(
                    Path(d), mode="camera_timestamp_xps_latch", config={},
                    frames=make_frames(3), latches=make_latches(3),
                    anchors=anchors_for(2), calibration=cal, velocity_by_frame=vel,
                )
                self.assertEqual(r["motion_estimates_valid"], 0, label)
                row = next(csv.DictReader((Path(d) / "motion_estimate.csv").open(encoding="utf-8")))
                self.assertEqual(row["motion_valid"], "False", label)
                self.assertEqual(row["center_x_mm"], "", label)
                self.assertTrue(row["reason"], label)

    def test_csv_string_false_and_empty_fields_are_not_truthy(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            frames[1]["valid"] = "False"
            frames[2]["saved_index"] = ""
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp", config={}, frames=frames
            )
            rows = list(csv.DictReader((Path(d) / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(rows[1]["frame_valid"], "False")
            self.assertEqual(rows[2]["saved_index"], "")
            self.assertEqual(r["camera_frames_valid"], 2)

    def test_missing_first_frame_index_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)[1:]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp", config={}, frames=frames
            )
            self.assertEqual(r["camera_frames_total"], 2)
            rows = list(csv.DictReader((Path(d) / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["frame_index"], "1")
            self.assertIn("frame_index_gap", rows[0]["status"])
            self.assertEqual(rows[0]["frame_valid"], "False")

    def test_duplicate_frame_index_and_missing_plus_extra_latch_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(3)
            frames[2]["frame_index"] = 1
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=make_latches(3), anchors=anchors_for(2),
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertIn(1, r["duplicate_frame_indices"])
            self.assertTrue(any("duplicate_frame_index:1" in e for e in r["errors"]))
        with tempfile.TemporaryDirectory() as d:
            frames = make_frames(4)
            latches = make_latches(4)
            # equal count (4/4) but latch 2 is missing and an extra latch 4 exists
            latches[2]["latch_index"] = 4
            anchors = [
                {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "start"},
                {"frame_index": 3, "latch_index": 3, "kind": "end", "evidence": "end"},
            ]
            r = write_sync_outputs(
                Path(d), mode="camera_timestamp_xps_latch", config={},
                frames=frames, latches=latches, anchors=anchors,
            )
            self.assertEqual(r["paired_frames"], 0)
            self.assertTrue(r["errors"])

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
