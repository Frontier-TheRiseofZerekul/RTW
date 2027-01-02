"""Exercise private replay retention without a game connection."""

import ast
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import cv2
import numpy as np

from decision_evidence import DecisionEvidence, MANIFEST_BYTES, SLOTS


class DecisionEvidenceTests(unittest.TestCase):
    def test_runtime_evidence_slots_are_registered(self):
        root = Path(__file__).resolve().parent
        missing = []
        for source in (root / "sweeper.py", root / "maintenance_live.py"):
            for call in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if not isinstance(call, ast.Call):
                    continue
                labels = [keyword.value.elts[0] for keyword in call.keywords
                          if keyword.arg == "failed_evidence" and isinstance(keyword.value, ast.Tuple)]
                if getattr(call.func, "attr", None) == "retain_decision_evidence" and call.args:
                    labels.append(call.args[0])
                missing.extend(f"{source.name}:{label.lineno}: {label.value}" for label in labels
                               if isinstance(label, ast.Constant) and label.value not in SLOTS)
        self.assertEqual(missing, [])

    def test_unknown_optional_slot_reports_unretained_without_creating_an_archive(self):
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            self.assertFalse(evidence.retain("../unknown", {"reason": "unrecognized diagnostic", "run_id": "run"},
                                             first_frame=1, last_frame=1))
            status = evidence.status()
            self.assertEqual(status["incomplete"], 1)
            self.assertEqual(status["last_unretained"]["error"], "unknown evidence slot")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_refusal_keeps_native_pixels_and_exact_rows_after_capture_rotation(self):
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            native = np.random.default_rng(2).integers(0, 256, (720, 1280, 3), dtype=np.uint8)
            evidence.capture(17, native, (360, 640, 3), at=123, phase="maintenance", after_input="1:2")
            rows = {"Guardian": [[48, 48], 120]}
            evidence.annotate(17, "treatment_rows_primary_draft", {"rows": rows})
            context = {"reason": "full wounded roster or selected quantities unreadable", "run_id": "run",
                       "git_revision": "build", "plan_revision": "plan"}
            self.assertTrue(evidence.retain("heal-refused", context, first_frame=17, last_frame=17))
            for frame_id in range(18, 48):
                evidence.capture(frame_id, native, native.shape, at=124, phase="army selection", after_input=None)
            evidence.close()

            with ZipFile(Path(directory) / "heal-refused.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["reason"], context["reason"])
                self.assertEqual(manifest["run_id"], "run")
                self.assertEqual(manifest["git_revision"], "build")
                self.assertEqual(manifest["plan_revision"], "plan")
                frame, = manifest["frames"]
                self.assertEqual(frame["frame"], 17)
                self.assertEqual(frame["recognition_shape"], [360, 640, 3])
                self.assertEqual(frame["after_input"], "1:2")
                self.assertEqual(frame["observations"]["treatment_rows_primary_draft"]["rows"], rows)
                data = archive.read(frame["file"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), frame["sha256"])
                np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR), native)
            self.assertEqual(evidence.status()["incomplete"], 0)

    def test_failed_gate_overlay_projects_from_recognition_pixels_and_deduplicates(self):
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            native = np.zeros((720, 1280, 3), dtype=np.uint8)
            region = ("OCR", 32, 40, 220, 180)
            for frame_id in (17, 18):
                evidence.capture(frame_id, native, (360, 640, 3), at=123, phase="maintenance", after_input=None)
                evidence.record_gate(frame_id, "refill_outfit_stock", matched=False,
                                     interpretation="Expected Isildur, Outfit identifies Balin", regions=(region, region))
                evidence.record_gate(frame_id, "later_gate", matched=False,
                                     interpretation="Another gate", regions=(region,))
            self.assertTrue(evidence.retain("maintenance-refused", {"reason": "wrong army"}, first_frame=17, last_frame=18))
            evidence.close()

            with ZipFile(Path(directory) / "maintenance-refused.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
                first, latest = manifest["frames"]
                self.assertNotIn("annotated_file", first)
                self.assertEqual(latest["annotated_file"], "marked-18.jpg")
                self.assertEqual(latest["first_unmet_gate"], "refill_outfit_stock")
                self.assertEqual(latest["viewport"], {"native_px": [0, 0, 1280, 720], "recognition_px": [0, 0, 640, 360]})
                self.assertEqual(latest["gates"]["refill_outfit_stock"]["regions"], [list(region)])
                overlay = cv2.imdecode(np.frombuffer(archive.read(latest["annotated_file"]), np.uint8), cv2.IMREAD_COLOR)
                original = cv2.imdecode(np.frombuffer(archive.read(latest["file"]), np.uint8), cv2.IMREAD_COLOR)
                self.assertEqual(overlay.shape, (405, 720, 3))
                self.assertGreater(int(overlay[110, 36, 2]), 160)
                self.assertLess(int(overlay[110, 32, 2]), 55)
                np.testing.assert_array_equal(original, native)

    def test_bounded_archive_names_and_byte_limit_report_omissions(self):
        with TemporaryDirectory() as directory, patch("decision_evidence.MAX_ARCHIVE_BYTES", MANIFEST_BYTES + 4096):
            evidence = DecisionEvidence(directory)
            native = np.random.default_rng(3).integers(0, 256, (64, 64, 3), dtype=np.uint8)
            readable = np.zeros_like(native)
            evidence.capture(1, native, native.shape, at=1, phase="army selection", after_input=None)
            evidence.capture(2, readable, readable.shape, at=2, phase="army selection", after_input="1:1")
            self.assertTrue(evidence.retain("dispatch-refused", {"reason": "preview unreadable"},
                                            first_frame=0, last_frame=2))
            evidence.close()

            path, = Path(directory).iterdir()
            self.assertEqual(path.name, "dispatch-refused.zip")
            self.assertLessEqual(path.stat().st_size, MANIFEST_BYTES + 4096)
            with ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["frames_over_byte_limit"], [1])
                self.assertEqual(manifest["frames_not_buffered"], 1)
                self.assertEqual([frame["frame"] for frame in manifest["frames"]], [2])
            self.assertEqual(evidence.status()["latest"]["dispatch-refused"]["omitted"], 2)

    def test_fort_bundle_prioritizes_the_focused_map_and_search_origin(self):
        with TemporaryDirectory() as directory, patch("decision_evidence.MAX_ARCHIVE_BYTES", MANIFEST_BYTES + 3000):
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            native = np.random.default_rng(12).integers(0, 256, (20, 20, 3), dtype=np.uint8)
            evidence.capture(10, native, native.shape, at=10, phase="observe owned forts", after_input=None)
            evidence.annotate(10, "fort_focus", {"base": [30, 40]})
            for frame in (11, 12):
                evidence.capture(frame, native, native.shape, at=frame, phase="observe owned forts", after_input=None)
            evidence.annotate(12, "fort_search", {"origin": [30, 40]})
            self.assertTrue(evidence.retain("fort-survey", {"reason": "native fort origin verified"},
                                            first_frame=10, last_frame=12))
            evidence.close()
            with ZipFile(Path(directory) / "fort-survey.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual([row["frame"] for row in manifest["frames"]], [10, 12])
            self.assertEqual(manifest["frames_sampled_out"], 1)

    def test_fort_move_saves_the_exact_control_and_new_frame_for_classification(self):
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            native = np.full((20, 20, 3), 12, dtype=np.uint8)
            evidence.capture(1, native, native.shape, at=1, phase="fort Move", after_input=None)
            evidence.annotate(1, "fort_move_source", {"base": [319, 480], "capacity": 5}, keep_for_phase=True)
            evidence.record_input(1, input_id="move")
            evidence.capture(2, native, native.shape, at=2, phase="fort Move", after_input="move")
            evidence.capture(3, native, native.shape, at=3, phase="fort Move", after_input="move")
            evidence.annotate(3, "fort_move_arrival", {"scene": "unclassified"})
            self.assertTrue(evidence.retain("fort-move-preview", {"reason": "post-Move screen unclassified"},
                                            first_frame=1, last_frame=3))
            evidence.close()
            with ZipFile(Path(directory) / "fort-move-preview.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual([row["frame"] for row in manifest["frames"]], [1, 3])
                self.assertEqual(manifest["inputs"], [{"frame": 1, "input_id": "move"}])

    def test_fort_transfer_archive_keeps_the_exact_quote_input_and_first_readback(self):
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            native = np.full((20, 20, 3), 12, dtype=np.uint8)
            evidence.capture(1, native, native.shape, at=1, phase="fort Move", after_input=None)
            evidence.capture(2, native, native.shape, at=2, phase="fort Move", after_input=None)
            evidence.annotate(2, "fort_transfer_quote", {"commander": "Isildur", "destination": [501, 1013]},
                              keep_for_phase=True)
            evidence.record_input(2, input_id="move", mutation=True)
            evidence.capture(3, native, native.shape, at=3, phase="fort Move", after_input="move")
            evidence.annotate(3, "fort_transfer_post_input", {"order_id": "order"})
            self.assertTrue(evidence.retain("fort-transfer", {"reason": "first native frame after dedicated Move"},
                                            first_frame=1, last_frame=3))
            evidence.close()
            with ZipFile(Path(directory) / "fort-transfer.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual([row["frame"] for row in manifest["frames"]], [2, 3])
            self.assertEqual(manifest["inputs"], [{"frame": 2, "input_id": "move", "mutation": True}])
            self.assertEqual(manifest["frames"][1]["observations"]["fort_transfer_post_input"], {"order_id": "order"})

    def test_fort_focus_survives_the_frame_budget_until_search_observation(self):
        native = np.zeros((64, 64, 3), dtype=np.uint8)
        budget = native.nbytes * 2
        with TemporaryDirectory() as directory, patch("decision_evidence.MAX_FRAME_BYTES", budget):
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)
            status = {"at": 10, "phase": "observe owned forts", "after_input": None}
            evidence.capture(10, native, native.shape, **status)
            evidence.annotate(10, "fort_focus", {"base": [30, 40]}, keep_for_phase=True)
            for frame in range(11, 16):
                evidence.capture(frame, native, native.shape, **status)
            evidence.annotate(15, "fort_search", {"origin": [30, 40]})
            self.assertLessEqual(evidence.frame_bytes, budget)
            self.assertTrue(evidence.retain("fort-survey", {"reason": "native fort origin verified"},
                                            first_frame=10, last_frame=15))
            for frame in (16, 17):
                evidence.capture(frame, native, native.shape, **status)
            self.assertEqual([row["frame"] for _, row in evidence.frames], [16, 17])
            self.assertLessEqual(evidence.frame_bytes, budget)
            evidence.close()
            with ZipFile(Path(directory) / "fort-survey.zip") as archive:
                manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual([row["frame"] for row in manifest["frames"]], [10, 15])

    def test_busy_archiver_cannot_queue_unbounded_frames(self):
        started, release = Event(), Event()
        with TemporaryDirectory() as directory:
            evidence = DecisionEvidence(directory)
            self.addCleanup(evidence.close)

            def write_bundle(*_):
                started.set()
                release.wait(timeout=3)
                return 1, 0

            with patch.object(evidence, "write_bundle", side_effect=write_bundle):
                context = {"reason": "unreadable"}
                self.assertTrue(evidence.retain("heal-refused", context, first_frame=1, last_frame=1))
                self.assertTrue(started.wait(timeout=2))
                self.assertTrue(evidence.retain("training-refused", context, first_frame=2, last_frame=2))
                self.assertFalse(evidence.retain("dispatch-refused", context, first_frame=3, last_frame=3))
                self.assertEqual(evidence.status()["incomplete"], 1)
                release.set()
                evidence.close()
