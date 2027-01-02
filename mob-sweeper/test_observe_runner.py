"""Deterministic tests for the passive runner observer."""

import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from observe_runner import EligibleIdle, InputTraceReview, LineTail, TraceReview, traced_frame
from observer_feed import ObserverFeed


class ObservationTests(unittest.TestCase):
    def test_two_no_action_barracks_visits_are_distinct_from_submitted_visit(self):
        review = TraceReview()

        def frame(at, scene):
            return review.observe({"time": at, "kind": "frame", "scene": scene, "fingerprint": scene})

        frame(0, "Map")
        frame(1, "Barracks")
        frame(2, "Conscript")
        review.observe({"time": 3, "kind": "maintenance_observation", "reason": "queue occupied"})
        first = frame(4, "Settlement")
        self.assertEqual(first[0]["kind"], "no_submission_observed_on_maintenance_visit")
        self.assertEqual(first[0]["reason"], "queue occupied")
        frame(9, "Barracks")
        second = frame(11, "Settlement")
        self.assertIn("repeated_maintenance_visits_without_observed_submission", [issue["kind"] for issue in second])
        frame(25, "Barracks")
        review.observe({"time": 27, "kind": "input", "mutation": True, "operation": "tap"})
        self.assertNotIn("no_submission_observed_on_maintenance_visit", [issue["kind"] for issue in frame(29, "Map")])

    def test_direct_trace_keeps_repeated_changed_fingerprint_swipes_separate_from_input_failure(self):
        review = InputTraceReview()
        events = []
        for index in range(5):
            events.extend(review.observe({"at": 10 + index * 1.9, "phase": "army selection", "action": "swipe",
                                          "args": [[0.15, 0.77], [0.15, 0.22], 450], "result": "sent",
                                          "frame": index, "fingerprint": f"changed-{index}"}))
        self.assertEqual([event["count"] for event in events], [3, 5])
        self.assertTrue(all(event["kind"] == "repeated_same_direction_swipe" for event in events))

    def test_direct_trace_does_not_infer_no_action_from_maintenance_span(self):
        review = InputTraceReview()
        review.observe({"at": 10.0, "phase": "maintenance", "action": "tap", "result": "sent"})
        review.observe({"at": 13.0, "phase": "maintenance", "action": "tap", "result": "sent"})
        findings = review.observe({"at": 17.0, "phase": "mob search", "action": "tap", "result": "sent"})
        self.assertEqual(findings[0]["kind"], "maintenance_input_span")
        self.assertIsNone(findings[0]["verified_screen_or_submission"])

    def test_idle_ignores_frames_scrolls_and_duplicate_progress_and_expires_on_stale_proof(self):
        elapsed = EligibleIdle()
        self.assertIsNone(elapsed.snapshot(10))
        elapsed.observation({"kind": "readiness", "time": 10, "verified": True, "eligible_count": 1, "valid_until": 20})
        elapsed.observation({"kind": "frame", "time": 12})
        elapsed.observation({"kind": "input", "time": 13, "operation": "swipe"})
        self.assertEqual(elapsed.snapshot(14)["continuous_without_progress_seconds"], 4)
        elapsed.observation({"kind": "progress", "time": 15, "verified": True, "id": "receipt-1"})
        elapsed.observation({"kind": "progress", "time": 17, "verified": True, "id": "receipt-1"})
        elapsed.observation({"kind": "readiness", "time": 18, "verified": True, "eligible_count": 1, "valid_until": 22})
        self.assertEqual(elapsed.snapshot(19)["continuous_without_progress_seconds"], 4)
        self.assertEqual(elapsed.snapshot(25), {"seconds": 12, "eligible_now": False,
                                                "continuous_without_progress_seconds": None})

    def test_frame_feed_preserves_sequence_and_verifies_exact_retained_image(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            feed = ObserverFeed(path)
            image = np.zeros((720, 1280, 3), dtype=np.uint8)
            self.assertTrue(feed.capture(17, image, at=100))
            self.assertTrue(feed.scene(17, "Barracks", at=101))
            self.assertTrue(feed.event("readiness", at=102, verified=True, eligible_count=1, valid_until=110))
            self.assertTrue(feed.close())
            capture, scene, readiness = [json.loads(line) for line in feed.events.read_text().splitlines()]
            self.assertEqual((capture["seq"], scene["seq"], scene["scene"], scene["recognized_at"]),
                             (17, 17, "Barracks", 101))
            self.assertIsNotNone(traced_frame(path, scene))
            self.assertTrue(readiness["verified"])
            (path / capture["image"]).write_bytes(b"file replaced after publication")
            self.assertIsNone(traced_frame(path, scene))

    def test_tail_waits_for_complete_line_and_resets_on_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            tail = LineTail(path)
            self.assertEqual(tail.read(), [])
            path.write_bytes(b"first\npartial")
            self.assertEqual(tail.read(), ["first"])
            with path.open("ab") as stream:
                stream.write(b" done\n")
            self.assertEqual(tail.read(), ["partial done"])
            path.replace(path.with_suffix(".old"))
            path.write_bytes(b"new\n")
            self.assertEqual(tail.read(), ["new"])


if __name__ == "__main__":
    unittest.main()
