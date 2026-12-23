import json
import tempfile
import threading
import types
import unittest
from pathlib import Path

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import main


class FakeCombo:
    def __init__(self, index):
        self._index = index

    def currentIndex(self):
        return self._index


class FakeCamera:
    def __init__(self):
        self._metadata_enabled = False
        self.timing_log = []
        self._info = {
            "metadata_enabled_readback": True,
            "metadata_timestamp_readback": True,
            "timestamp_clock_frequency_hz": 40000000.0,
        }

    def set_metadata_enabled(self, enabled):
        self._metadata_enabled = bool(enabled)
        return dict(self._info) if enabled else {}

    def reset_timing_session(self):
        self.timing_log = []

    def metadata_info(self):
        return dict(self._info)

    def stop_acquisition(self):
        return None


class FakeLatch:
    max_points = 499999

    def __init__(self, transport, positioners):
        self.positioners = positioners
        self.configured = None
        self.started = False
        self.cleaned = False

    def configure(self, nb_points):
        self.configured = nb_points

    def start(self):
        self.started = True
        return 7

    def stop_and_save(self):
        return types.SimpleNamespace(to_dict=lambda: {"stopped": True})

    def read_all(self, allow_partial=False):
        rows = (
            types.SimpleNamespace(index=0, raw_x="1.0", raw_y="2.0"),
            types.SimpleNamespace(index=1, raw_x="1.5", raw_y="2.0"),
        )
        return types.SimpleNamespace(rows=rows, issues=(), truncated=False)

    def cleanup(self):
        self.cleaned = True
        return types.SimpleNamespace(ok=True, to_dict=lambda: {"ok": True})


class SyncMainIntegrationTests(unittest.TestCase):
    def _window(self, mode_index, camera):
        w = types.SimpleNamespace()
        w._sync_mode = types.MethodType(main.LogicWindow._sync_mode, w)
        w._sync_prepare_for_scan = types.MethodType(
            main.LogicWindow._sync_prepare_for_scan, w
        )
        w._sync_finalize_after_scan = types.MethodType(
            main.LogicWindow._sync_finalize_after_scan, w
        )
        w._refresh_sync_status = types.MethodType(
            main.LogicWindow._refresh_sync_status, w
        )
        w.combo_sync_mode = FakeCombo(mode_index)
        w.camera = camera
        w.camera_lock = threading.Lock()
        w._scan_is_fly = True
        w._fly_planned_total = 2
        w.save_dir = tempfile.mkdtemp()
        w._session_frame_start = 0
        w._fly_path_mode = "uniform_raster"
        w._sync_state = None
        w._log = []
        w.log_info = lambda msg: w._log.append(("info", msg))
        w.log_warning = lambda msg: w._log.append(("warning", msg))
        w.log_error = lambda msg: w._log.append(("error", msg))
        w._save_raw_frames_enabled = lambda: False
        w.worker = types.SimpleNamespace(frame_meta=[
            {"idx": 0, "line": 0, "direction": 1, "segment": "raster",
             "timing": {"frame_index": 0}},
            {"idx": 1, "line": 0, "direction": 1, "segment": "raster",
             "timing": {"frame_index": 1}},
        ])
        w._fly_r2_case = lambda: None
        return w

    def test_camera_only_prepare_and_finalize(self):
        cam = FakeCamera()
        w = self._window(1, cam)
        w._sync_prepare_for_scan({})
        self.assertEqual(w._sync_state["mode"], "camera_timestamp")
        cam.timing_log = [
            {"frame_index": 0, "camera_timestamp_ticks": 1000,
             "camera_timestamp_frequency": 40000000.0, "frame_valid": True},
            {"frame_index": 1, "camera_timestamp_ticks": 1469,
             "camera_timestamp_frequency": 40000000.0, "frame_valid": True},
        ]
        w._sync_finalize_after_scan()
        out = Path(w.save_dir) / "sync"
        self.assertTrue((out / "camera_frames.csv").is_file())
        report = json.loads((out / "sync_quality_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["mode"], "camera_timestamp")
        self.assertEqual(report["camera_frames_attempted"] if "camera_frames_attempted" in report else report["camera_frames_total"], 2)
        self.assertEqual(report["camera_frames_saved"], 2)
        self.assertEqual(report["paired_frames"], 0)

    def test_legacy_does_not_write_sync(self):
        cam = FakeCamera()
        w = self._window(0, cam)
        w._sync_prepare_for_scan({})
        w.worker.frame_meta = []
        w._sync_finalize_after_scan()
        self.assertFalse((Path(w.save_dir) / "sync").exists())

    def test_latch_mode_prepare_finalize_with_fake_adapter(self):
        import sync.xps_latch as xl

        orig = xl.XpsExternalLatch
        xl.XpsExternalLatch = FakeLatch
        try:
            cam = FakeCamera()
            w = self._window(2, cam)
            pos = types.SimpleNamespace(_xps=object(), _sid=1)
            w.motion = types.SimpleNamespace(
                xps=pos,
                axis_stage=lambda axis: ("GroupTraj.X", "GroupTraj.Y")[axis],
            )
            w._sync_prepare_for_scan({})
            self.assertTrue(w._sync_state["latch"].started)
            self.assertEqual(w._sync_state["latch_event_id"], 7)
            cam.timing_log = [
                {"frame_index": 0, "camera_timestamp_ticks": 1000,
                 "camera_timestamp_frequency": 40000000.0, "frame_valid": True},
                {"frame_index": 1, "camera_timestamp_ticks": 1469,
                 "camera_timestamp_frequency": 40000000.0, "frame_valid": True},
            ]
            w._sync_finalize_after_scan()
            out = Path(w.save_dir) / "sync"
            self.assertTrue((out / "xps_external_latch.csv").is_file())
            report = json.loads((out / "sync_quality_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["latch_records"], 2)
            self.assertEqual(report["paired_frames"], 0)
            self.assertIn("no_pairing_anchor_evidence", report["errors"])
        finally:
            xl.XpsExternalLatch = orig


if __name__ == "__main__":
    unittest.main()
