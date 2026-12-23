import csv
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from sync.offline_process import process_offline
from sync.pipeline import write_sync_outputs

HIGH_TICK = (1 << 63) + 987654321


def raw_frames(n=3):
    return [{
        "frame_index": i,
        "saved_index": i,
        "filename": f"scandata.h5#row={i}",
        "camera_timestamp_ticks": HIGH_TICK + i * 469000,
        "camera_timestamp_frequency": 40_000_000.0,
        "host_perf_counter_ns": 1_000_000_000 + i * 11_725_000,
        "exposure_time_actual_s": 0.000397295775,
        "valid": True,
        "segment": "pvt",
    } for i in range(n)]


def raw_latches(n=3, edge="start"):
    return [{
        "latch_index": i, "raw_x": str(1.0 + i * 0.5), "raw_y": str(2.0 + i * 0.25),
        "x_unit": "controller_raw_uncalibrated", "y_unit": "controller_raw_uncalibrated",
        "edge_state": edge, "edge": edge, "valid": True,
        "status": "synthetic",
    } for i in range(n)]


def edge_derivation(derived="start"):
    return {
        "version": "edge-derivation-v1",
        "calibration_version": "cal-synthetic-v1",
        "derived_edge": derived,
        "evidence": "synthetic FIRE polarity/wiring/device calibration record",
        "device_id": "SYNTHETIC Zyla + XPS-D",
        "camera_serial": "SYNTH-CAM-001",
        "controller_id": "SYNTH-XPS-D-001",
        "input_channel": "GPIO5 Sync Input 1",
        "fireall_polarity": "FIRE falling; conditioned Sync Input 1 rising",
        "wiring": "AUX OUT1 FIRE -> LT1016 -> GPIO5 Sync Input 1",
        "wiring_version": "wiring-v1",
        "applicable_scope": "Zyla 5.5 1024 ROI Global 0.4ms + XPS external latch divisor1",
        "validated": True,
    }


RAW_IDENTITY = {
    "camera_config": {"serial": "SYNTH-CAM-001", "model": "SYNTHETIC Zyla 5.5"},
    "device_id": "SYNTHETIC Zyla + XPS-D",
    "controller_id": "SYNTH-XPS-D-001",
    "input_channel": "GPIO5 Sync Input 1",
    "fireall_polarity": "FIRE falling; conditioned Sync Input 1 rising",
    "wiring_version": "wiring-v1",
    "wiring": "AUX OUT1 FIRE -> LT1016 -> GPIO5 Sync Input 1",
    "applicable_scope": "Zyla 5.5 1024 ROI Global 0.4ms + XPS external latch divisor1",
}


def make_raw(d: Path):
    raw = d / "raw_sync"
    cfg = {"sync_mode": "camera_timestamp_xps_latch", "software_version": "synthetic-raw"}
    cfg.update(RAW_IDENTITY)
    write_sync_outputs(
        raw, mode="camera_timestamp_xps_latch",
        config=cfg,
        frames=raw_frames(), latches=raw_latches(),
        nominal_frame_period_s=0.011724845,
    )
    return raw


def make_cfg(d: Path, anchors=True, velocity=True):
    cfg = {
        "mode": "camera_timestamp_xps_latch",
        "calibration_version": "cal-synthetic-v1",
        "calibration": {
            "version": "cal-synthetic-v1",
            "calibrated": True,
            "edge_known": True,
            "edge": "start",
            "latency_s": 0.000010,
            "x_scale_to_mm": 1.0,
            "y_scale_to_mm": 1.0,
            "x_direction": 1.0,
            "y_direction": 1.0,
            "x_offset_mm": 0.0,
            "y_offset_mm": 0.0,
            "units_confirmed": True,
        },
    }
    if anchors:
        cfg["anchors"] = [
            {"frame_index": 0, "latch_index": 0, "kind": "start", "evidence": "synthetic start"},
            {"frame_index": 2, "latch_index": 2, "kind": "end", "evidence": "synthetic end"},
        ]
    if velocity:
        vp = d / "velocity.csv"
        with vp.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["frame_index", "vx", "vy", "ax", "ay", "uniform"])
            for i in range(3):
                w.writerow([i, 0, 50, 0, 0, "True"])
        cfg["velocity_source"] = {
            "type": "csv", "path": "velocity.csv", "version": "vel-synthetic-v1",
            "method": "synthetic constant velocity",
        }
    cp = d / "processing.json"
    cp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cp


class SyncOfflineProcessTests(unittest.TestCase):
    def test_unknown_raw_edge_with_independent_derivation_offline(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = d / "raw_unknown"
            raw_cfg = {"sync_mode": "camera_timestamp_xps_latch", "software_version": "synthetic"}
            raw_cfg.update(RAW_IDENTITY)
            write_sync_outputs(
                raw, mode="camera_timestamp_xps_latch",
                config=raw_cfg,
                frames=raw_frames(), latches=raw_latches(edge="unknown"),
                nominal_frame_period_s=0.011724845,
            )
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["calibration"]["edge_derivation"] = edge_derivation("start")
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            out = d / "out"
            report = process_offline(raw, out, cfg)
            self.assertEqual(report["paired_frames"], 3)
            self.assertEqual(report["motion_estimates_valid"], 3)
            self.assertEqual(report["errors"], [])
            lrows = list(csv.DictReader((out / "xps_external_latch.csv").open(encoding="utf-8")))
            self.assertEqual(lrows[0]["raw_edge_state"], "unknown")
            self.assertEqual(lrows[0]["edge_source"], "derived_calibration")
            # Raw input remains untouched and still says unknown.
            rrows = list(csv.DictReader((raw / "xps_external_latch.csv").open(encoding="utf-8")))
            self.assertEqual(rrows[0]["edge_state"], "unknown")
            manifest = json.loads((out / "offline_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["calibration"]["edge_derivation"]["fireall_polarity"],
                             "FIRE falling; conditioned Sync Input 1 rising")

    def test_conflicting_raw_and_calibrated_edge_offline_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = d / "raw_start"
            raw_cfg = {"sync_mode": "camera_timestamp_xps_latch", "software_version": "synthetic"}
            raw_cfg.update(RAW_IDENTITY)
            write_sync_outputs(
                raw, mode="camera_timestamp_xps_latch",
                config=raw_cfg,
                frames=raw_frames(), latches=raw_latches(edge="start"),
                nominal_frame_period_s=0.011724845,
            )
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["calibration"]["edge"] = "end"
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 0)
            self.assertEqual(report["motion_estimates_valid"], 0)
            self.assertTrue(any("raw_calibration_edge_conflict" in e for e in report["errors"]))

    def test_latch_rows_exceeding_configured_capacity_are_unpaired(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            acq_path = raw / "acquisition_config.json"
            acq = json.loads(acq_path.read_text(encoding="utf-8"))
            acq["latch"] = {"nb_points": 2, "source": "synthetic"}
            acq_path.write_text(json.dumps(acq, ensure_ascii=False, indent=2), encoding="utf-8")
            cfg = make_cfg(d)
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 0)
            self.assertEqual(report["motion_estimates_valid"], 0)
            self.assertTrue(any("latch_rows_exceed_configured_nb_points:3>2" in e
                                for e in report["errors"]))
            cfg_out = json.loads((d / "out" / "acquisition_config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_out["offline_processing"]["latch_capacity"]["configured_nb_points"], 2)

    def test_top_level_and_inner_calibration_version_conflict_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["calibration_version"] = "different-top-version"
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 0)
            self.assertEqual(report["motion_estimates_valid"], 0)
            self.assertTrue(any("calibration_version_mismatch" in e for e in report["errors"]))

    def test_actual_h5_file_row_count_marks_missing_rows(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(2, 2, 2), dtype=np.uint16)
            cfg = make_cfg(d)
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["camera_frames_reconstructable"], 2)
            self.assertTrue(any("h5_row_out_of_range" in e for e in report["errors"]))
            manifest = json.loads((d / "out" / "offline_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["h5_validation"]["checked"])
            self.assertEqual(manifest["h5_validation"]["row_count"], 2)

    def test_frame_with_different_directory_same_h5_name_is_not_verified(self):
        import h5py
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype="uint16")
            frames_path = raw / "camera_frames.csv"
            with frames_path.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            rows[1]["filename"] = "different_scan/scandata.h5#row=1"
            with frames_path.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
            report = process_offline(raw, d / "out", make_cfg(d))
            self.assertEqual(report["paired_frames"], 3)
            self.assertEqual(report["camera_frames_reconstructable"], 2)
            self.assertTrue(any(
                "h5_file_missing:different_scan/scandata.h5" in e
                for e in report["errors"]
            ))
            map_rows = list(csv.DictReader(
                (d / "out" / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertEqual([r["reconstruction_valid"] for r in map_rows],
                             ["True", "False", "True"])

    def test_directory_qualified_h5_must_match_its_full_path(self):
        import h5py
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            (raw / "different_scan").mkdir()
            with h5py.File(raw / "different_scan" / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype="uint16")
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype="uint16")
            frames_path = raw / "camera_frames.csv"
            with frames_path.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            rows[1]["filename"] = "different_scan/scandata.h5#row=1"
            with frames_path.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
            report = process_offline(raw, d / "out", make_cfg(d))
            self.assertEqual(report["camera_frames_reconstructable"], 3)
            self.assertEqual(report["errors"], [])

    def test_motion_export_requires_valid_motion_but_image_export_remains(self):
        import h5py
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype="uint16")
            report = process_offline(raw, d / "out", make_cfg(d, velocity=False))
            self.assertEqual(report["paired_frames"], 3)
            self.assertEqual(report["motion_estimates_valid"], 0)
            self.assertEqual(report["motion_estimates_image_export_ready"], 3)
            self.assertEqual(report["motion_estimates_motion_export_ready"], 0)
            motion_rows = list(csv.DictReader(
                (d / "out" / "motion_estimate.csv").open(encoding="utf-8")))
            self.assertTrue(all(r["image_export_ready"] == "True" for r in motion_rows))
            self.assertTrue(all(r["export_ready"] == "False" for r in motion_rows))
            self.assertTrue(all(r["motion_export_ready"] == "False" for r in motion_rows))
            map_rows = list(csv.DictReader(
                (d / "out" / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertTrue(all(r["export_ready"] == "True" for r in map_rows))

    def test_explicit_missing_h5_does_not_fallback_to_default(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype=np.uint16)
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["h5_path"] = "explicit_missing.h5"
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 3)  # no-image pairing preserved
            self.assertEqual(report["camera_frames_reconstructable"], 0)
            self.assertTrue(any("h5_explicit_path_missing" in e for e in report["errors"]))
            manifest = json.loads((d / "out" / "offline_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["h5_validation"]["explicit_h5_path_missing"])

    def test_frame_referencing_other_h5_is_not_verified_from_default_file(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            with h5py.File(raw / "scandata.h5", "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype=np.uint16)
            frames_path = raw / "camera_frames.csv"
            with frames_path.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            rows[1]["filename"] = "other.h5#row=1"
            with frames_path.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
            cfg = make_cfg(d)
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 3)
            self.assertEqual(report["camera_frames_reconstructable"], 2)
            self.assertTrue(any("h5_file_missing:other.h5" in e for e in report["errors"]))
            map_rows = list(csv.DictReader(
                (d / "out" / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertEqual([r["reconstruction_valid"] for r in map_rows],
                             ["True", "False", "True"])

    def test_explicit_h5_path_map_allows_recorded_migration(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            relocated = d / "migrated" / "scandata.h5"
            relocated.parent.mkdir(parents=True)
            with h5py.File(relocated, "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype=np.uint16)
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["h5_path_map"] = {"scandata.h5": str(relocated)}
            data["h5_path_migration_evidence"] = "SYNTHETIC recorded move"
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["camera_frames_reconstructable"], 3)
            self.assertEqual(report["errors"], [])
            rows = list(csv.DictReader(
                (d / "out" / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertEqual(rows[0]["h5_file_verified"], "True")
            frames = list(csv.DictReader(
                (d / "out" / "camera_frames.csv").open(encoding="utf-8")))
            self.assertTrue(all(r["h5_path_migrated"] == "True" for r in frames))
            manifest = json.loads((d / "out" / "offline_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["h5_validation"]["migration_evidence"],
                             "SYNTHETIC recorded move")

    def test_explicit_h5_cannot_silently_use_wrong_basename(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            wrong = d / "wrongname.h5"
            with h5py.File(wrong, "w") as f:
                f.create_dataset("data", shape=(3, 2, 2), dtype=np.uint16)
            cfg = make_cfg(d)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            data["h5_path"] = str(wrong)
            cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["camera_frames_reconstructable"], 0)
            self.assertTrue(any("h5_file_identity_mismatch" in e for e in report["errors"]))

    def test_true_positive_offline_process_and_raw_preservation(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            cfg = make_cfg(d)
            out = d / "out"
            report = process_offline(raw, out, cfg)
            self.assertEqual(report["camera_frames_total"], 3)
            self.assertEqual(report["latch_records"], 3)
            self.assertEqual(report["paired_frames"], 3)
            self.assertEqual(report["motion_estimates_valid"], 3)
            self.assertEqual(report["errors"], [])
            for name in ("acquisition_config.json", "camera_frames.csv", "xps_external_latch.csv",
                         "frame_position_map.csv", "motion_estimate.csv",
                         "sync_quality_report.json", "sync_log.txt"):
                self.assertTrue((out / name).is_file(), name)
                self.assertEqual(
                    (raw / name).read_bytes(),
                    (out / "raw_input" / name).read_bytes(),
                    name,
                )
            raw_rows = list(csv.DictReader((raw / "camera_frames.csv").open(encoding="utf-8")))
            out_rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(raw_rows[0]["camera_timestamp_ticks"], str(HIGH_TICK))
            self.assertEqual(out_rows[0]["camera_timestamp_ticks"], str(HIGH_TICK))
            manifest = json.loads((out / "offline_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["calibration_version"], "cal-synthetic-v1")
            self.assertEqual(manifest["velocity_source"]["version"], "vel-synthetic-v1")
            self.assertEqual(manifest["anchors"][0]["evidence"], "synthetic start")
            out_cfg = json.loads((out / "acquisition_config.json").read_text(encoding="utf-8"))
            self.assertEqual(out_cfg["offline_processing"]["calibration_version"], "cal-synthetic-v1")
            self.assertEqual(out_cfg["offline_processing"]["raw_files"]["camera_frames.csv"]["sha256"],
                             hashlib.sha256((raw / "camera_frames.csv").read_bytes()).hexdigest())
            row = next(csv.DictReader((out / "motion_estimate.csv").open(encoding="utf-8")))
            self.assertAlmostEqual(
                float(row["end_y_mm"]) - float(row["start_y_mm"]),
                50.0 * 0.000397295775,
            )

    def test_offline_refuses_nonempty_output(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            cfg = make_cfg(d)
            out = d / "out"
            out.mkdir()
            (out / "x.txt").write_text("x", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                process_offline(raw, out, cfg)

    def test_csv_string_false_and_empty_saved_index(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            p = raw / "camera_frames.csv"
            rows = list(csv.DictReader(p.open(encoding="utf-8")))
            rows[1]["frame_valid"] = "False"
            rows[2]["saved_index"] = ""
            with p.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
            cfg = make_cfg(d)
            out = d / "out"
            report = process_offline(raw, out, cfg)
            out_rows = list(csv.DictReader((out / "camera_frames.csv").open(encoding="utf-8")))
            self.assertEqual(out_rows[1]["frame_valid"], "False")
            self.assertEqual(out_rows[2]["saved_index"], "")
            self.assertEqual(report["paired_frames"], 2)  # frame 0 and end-anchor frame 2
            mp = list(csv.DictReader((out / "frame_position_map.csv").open(encoding="utf-8")))
            self.assertEqual(mp[1]["match_valid"], "False")
            self.assertEqual(mp[1]["reason"], "camera_frame_invalid")

    def test_duplicate_latch_index_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            p = raw / "xps_external_latch.csv"
            rows = list(csv.DictReader(p.open(encoding="utf-8")))
            rows[2]["latch_index"] = "1"
            with p.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
            out = d / "out"
            report = process_offline(raw, out, make_cfg(d))
            self.assertEqual(report["paired_frames"], 0)
            self.assertTrue(any("duplicate_latch_index" in e for e in report["errors"]))
            self.assertIn(1, report["duplicate_latch_indices"])

    def test_no_anchors_stays_diagnostic(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = make_raw(d)
            cfg = make_cfg(d, anchors=False, velocity=True)
            report = process_offline(raw, d / "out", cfg)
            self.assertEqual(report["paired_frames"], 0)
            self.assertEqual(report["motion_estimates_valid"], 0)
            self.assertIn("no_pairing_anchor_evidence", report["errors"])

    def test_camera_only_offline(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            raw = d / "raw_sync"
            write_sync_outputs(
                raw, mode="camera_timestamp", config={"sync_mode": "camera_timestamp"},
                frames=raw_frames(),
            )
            cp = d / "cfg.json"
            cp.write_text(json.dumps({"mode": "camera_timestamp"}), encoding="utf-8")
            out = d / "out"
            report = process_offline(raw, out, cp)
            self.assertEqual(report["mode"], "camera_timestamp")
            self.assertEqual(report["paired_frames"], 0)
            self.assertTrue((out / "camera_frames.csv").is_file())


if __name__ == "__main__":
    unittest.main()
