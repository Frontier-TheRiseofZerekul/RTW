"""Deterministic tests for the passive runner observer."""

import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import numpy as np

from observe_runner import EligibleIdle, FeedCoverage, InputTraceReview, LineTail, TraceReview, atomic_json, monitor, traced_frame
from observer_feed import ObserverFeed


class ObservationTests(unittest.TestCase):
    def test_snapshot_is_published_after_a_brief_windows_reader_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "current.json"
            atomic_json(path, {"sequence": 1})
            locked = PermissionError("Access is denied")
            locked.winerror = 5
            replace = Path.replace
            attempts = []

            def replace_once_unlocked(source, target):
                attempts.append(target)
                if len(attempts) == 1:
                    raise locked
                return replace(source, target)

            with (patch.object(type(path), "replace", replace_once_unlocked),
                  patch("observe_runner.time.sleep") as sleep):
                atomic_json(path, {"sequence": 2})
            sleep.assert_called_once_with(0.01)
            self.assertEqual(attempts, [path, path])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"sequence": 2})

    def test_no_input_is_reported_at_ten_without_waiting_for_another_action(self):
        review = TraceReview()
        review.observe({"kind": "input", "time": 10, "phase": "search result focus", "input_id": "first"})
        self.assertIsNone(review.no_input_finding(19.99, running=True))
        self.assertIsNone(review.no_input_finding(20, running=False))
        finding = review.no_input_finding(20, running=True)
        self.assertEqual((finding["kind"], finding["phase"], finding["last_input_id"]),
                         ("no_input_or_workflow_recheck", "search result focus", "first"))
        self.assertIsNone(review.no_input_finding(21, running=True))
        review.observe({"kind": "workflow_refresh", "time": 21.5})
        self.assertIsNone(review.no_input_finding(31, running=True))
        self.assertEqual(review.no_input_finding(31.5, running=True)["seconds"], 21.5)

    def test_native_recheck_start_and_completion_share_one_watchdog_tick(self):
        review = TraceReview()
        review.observe({"kind": "input", "time": 10, "phase": "search result focus", "input_id": "first"})
        review.observe({"kind": "workflow_check_started", "time": 20})
        self.assertIsNone(review.no_input_finding(20.9, running=True))
        review.observe({"kind": "workflow_refresh", "time": 21.286, "started_at": 20})
        self.assertIsNone(review.no_input_finding(29.9, running=True))
        self.assertEqual(review.no_input_finding(30, running=True)["kind"], "no_input_or_workflow_recheck")

    def test_repeated_opposite_swipes_report_once_until_new_verified_progress(self):
        review = TraceReview()
        findings = []
        for i in range(7):
            at = 100 + i
            if i == 1:
                review.observe({"kind": "progress", "time": at, "verified": True, "id": "receipt-1"})
            if i == 3:
                review.observe({"kind": "progress", "time": at, "verified": True, "id": "receipt-1"})
            direction = [[.1, .2], [.1, .7]][::(-1 if i % 2 else 1)]
            findings.extend(review.observe({"kind": "input", "time": at, "phase": "maintenance",
                                            "operation": "swipe", "position": direction, "input_id": str(i)}))
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["pattern"], "alternating")
        self.assertEqual(findings[0]["input_ids"], ["1", "2", "3", "4"])

    def test_monitor_keeps_failure_clip_when_runner_is_silent_and_exposes_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "watcher"
            output.mkdir()
            feed = ObserverFeed(root / ".tmp" / "observer-feed")
            feed.capture(17, np.zeros((180, 320, 3), dtype=np.uint8), at=100, scene="map")
            feed.event("input", at=101, input_id="last", operation="tap", frame=17, phase="search result focus")
            self.assertTrue(feed.close())
            atomic_json(root / "report.json", {"updated": "test", "state": "looking for a mob",
                                               "observer": {"run_id": feed.run_id},
                                               "runner_source": {"git_revision": "current"},
                                               "effective_plan_revision": "wrong"})
            with (
                patch("observe_runner.time.monotonic", side_effect=[10, 10, 10.1, 12]),
                patch("observe_runner.time.time", side_effect=[110.5, 111]),
                patch("observe_runner.time.sleep"),
            ):
                monitor(root, output, duration=1, poll=0.1, expected_build="current", expected_plan="requested")
            current = json.loads((output / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(current["report"]["build"], "current")
            mismatch, stall = current["findings"]
            self.assertEqual(mismatch["identity"]["plan"], {"expected": "requested", "observed": "wrong"})
            self.assertEqual(stall["kind"], "no_input_or_workflow_recheck")
            clip = json.loads((output / stall["clip"]).read_text(encoding="utf-8"))
            self.assertEqual(clip["finding"]["last_input_id"], "last")
            self.assertTrue((output / clip["screenshots"][0]["file"]).is_file())

    def test_new_run_monitor_ignores_prior_report_but_flags_a_new_wrong_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "watcher"
            output.mkdir()
            feed = ObserverFeed(root / ".tmp" / "observer-feed")
            feed.capture(17, np.zeros((180, 320, 3), dtype=np.uint8), at=100, scene="map")
            feed.event("input", at=101, input_id="last", operation="tap", frame=17, phase="search result focus")
            self.assertTrue(feed.close())
            report_path = root / "report.json"
            atomic_json(report_path, {"state": "looking for a mob", "trace_epoch": 100_000_000,
                                      "observer": {"run_id": feed.run_id},
                                      "runner_source": {"git_revision": "prior"}})

            def replace_prior_report(_):
                atomic_json(report_path, {"state": "looking for a mob", "trace_epoch": 202_000_000,
                                          "runner_source": {"git_revision": "unexpected"}})

            with (
                patch("observe_runner.time.monotonic", side_effect=[10, 10, 10.1, 12]),
                patch("observe_runner.time.time", side_effect=[201, 203]),
                patch("observe_runner.time.sleep", side_effect=replace_prior_report),
            ):
                monitor(root, output, duration=1, poll=0.1, expected_build="current", not_before=200)
            current = json.loads((output / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(current["report"]["build"], "unexpected")
            self.assertEqual(current["observer_coverage"]["run_id"], None)
            self.assertEqual([issue["kind"] for issue in current["findings"]], ["unexpected_runner_identity"])
            self.assertEqual(current["findings"][0]["identity"]["build"]["observed"], "unexpected")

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
        self.assertEqual([issue["kind"] for issue in frame(29, "Map")],
                         ["maintenance_submission_without_observed_receipt"])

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

    def test_state_changing_input_ends_readiness_until_fresh_proof(self):
        elapsed = EligibleIdle()
        elapsed.observation({"kind": "readiness", "time": 10, "verified": True, "eligible_count": 1, "valid_until": 12})
        elapsed.observation({"kind": "input", "time": 10.4, "mutation": True})
        self.assertEqual(elapsed.snapshot(20), {"seconds": 0.4, "eligible_now": False,
                                                "continuous_without_progress_seconds": None})

    def test_monitor_joins_latest_input_with_both_frames_and_publishes_idle_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            feed = ObserverFeed(root / ".tmp" / "observer-feed")
            output = root / "watcher"
            output.mkdir()
            old_input = {"at": 98, "input_id": "old:1", "frame": 1, "action": "tap", "result": "sent"}
            (root / ".tmp" / "live-inputs.jsonl").write_text(json.dumps(old_input) + "\n", encoding="utf-8")
            feed.capture(17, np.zeros((180, 320, 3), dtype=np.uint8), at=100, scene="map")
            feed.event("input", at=101, input_id="new:1", operation="tap", frame=17)
            feed.capture(18, np.full((180, 320, 3), 128, dtype=np.uint8), at=101.2,
                         scene="search", after_input="new:1")
            feed.event("readiness", at=101.25, verified=True, eligible_count=1, valid_until=102.5)
            self.assertTrue(feed.close())
            with patch("observe_runner.time.monotonic", side_effect=[10, 10, 10.1, 12]), \
                 patch("observe_runner.time.time", side_effect=[101.5, 103]), \
                 patch("observe_runner.time.sleep"), patch("observe_runner.atomic_json", wraps=atomic_json) as publish:
                monitor(root, output, duration=1, poll=0.1)
            self.assertEqual(publish.call_count, 2)
            first = publish.call_args_list[0].args[1]
            current = json.loads((output / "current.json").read_text(encoding="utf-8"))
            self.assertTrue(first["performance"]["verified_eligible_idle"]["eligible_now"])
            self.assertEqual(current["last_input"]["input_id"], "new:1")
            self.assertEqual(current["input_capture"]["scene"], "map")
            self.assertEqual(current["first_capture_after_input"]["scene"], "search")
            self.assertTrue(current["input_capture"]["thumbnail"]["sha256"])
            self.assertTrue(current["first_capture_after_input"]["thumbnail"]["sha256"])
            self.assertEqual(current["performance"]["verified_eligible_idle"],
                             {"seconds": 1.25, "eligible_now": False, "continuous_without_progress_seconds": None})

    def test_full_observer_queue_reports_lost_send_frame_and_receipt_without_showing_old_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            feed = ObserverFeed(root / ".tmp" / "observer-feed")
            output = root / "watcher"
            output.mkdir()
            entered, release = Event(), Event()
            capture = feed._capture
            unpaired_send = {"at": 103, "input_id": "send", "frame": 17, "action": "tap", "result": "sent"}
            (root / ".tmp" / "live-inputs.jsonl").write_text(json.dumps(unpaired_send) + "\n", encoding="utf-8")

            def slow_capture(*args):
                entered.set()
                if not release.wait(5):
                    raise ValueError("test gate did not release")
                return capture(*args)

            with patch.object(feed, "_capture", side_effect=slow_capture):
                try:
                    self.assertTrue(feed.event("input", at=100, input_id="prior", operation="tap"))
                    self.assertTrue(feed.capture(17, np.zeros((60, 90, 3), dtype=np.uint8), at=101))
                    self.assertTrue(entered.wait(5))
                    for _ in range(feed.queue.maxsize):
                        self.assertTrue(feed.event("timing", at=102, stage="capture", elapsed_ms=1))
                    self.assertFalse(feed.event("input", at=103, input_id="send", frame=17, mutation=True,
                                                operation="tap", phase="army order", result="sent"))
                    self.assertFalse(feed.capture(18, np.zeros((60, 90, 3), dtype=np.uint8), at=104,
                                                  after_input="send", phase="army order"))
                    self.assertFalse(feed.event("progress", at=105, id="outbound:send", verified=True))
                finally:
                    release.set()
                    self.assertTrue(feed.close())

            with patch("observe_runner.time.monotonic", side_effect=[10, 10, 12]), patch("observe_runner.time.sleep"):
                monitor(root, output, duration=1, poll=0.1)
            current = json.loads((output / "current.json").read_text(encoding="utf-8"))
            gap = current["observer_coverage"]["gap"]
            self.assertEqual(gap["dropped_total"], 3)
            self.assertEqual(gap["counts"], {"input": 1, "frame": 1, "progress": 1})
            self.assertEqual(gap["last_missing"] - gap["first_missing"], 2)
            self.assertEqual(gap["latest_by_kind"]["input"]["input_id"], "send")
            self.assertEqual(gap["latest_by_kind"]["input"]["phase"], "army order")
            self.assertEqual(gap["latest_by_kind"]["frame"]["after_input"], "send")
            self.assertEqual(gap["latest_by_kind"]["frame"]["frame"], 18)
            self.assertEqual(gap["latest_by_kind"]["progress"]["id"], "outbound:send")
            self.assertIsNone(current["last_input"])
            self.assertIsNone(current["first_capture_after_input"])
            self.assertEqual(current["last_recorded_input"]["input_id"], "prior")

    def test_monitor_reads_pinned_input_path_and_ignores_an_older_run_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "watcher"
            output.mkdir()
            temp = root / ".tmp"
            temp.mkdir()
            (root / "report.json").write_text(json.dumps({"trace_epoch": 2000}), encoding="utf-8")
            old = {"at": 98, "input_id": "1000:3", "frame": 70, "action": "tap", "result": "sent", "dispatch_ms": 990}
            current = {**old, "at": 99, "input_id": "2000:1", "frame": 71, "dispatch_ms": 50}
            (temp / "live-inputs.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
            pinned = temp / "pinned-inputs.jsonl"
            pinned.write_text("\n".join(map(json.dumps, (old, current))) + "\n", encoding="utf-8")
            with patch("observe_runner.time.monotonic", side_effect=[10, 10, 12]), patch("observe_runner.time.sleep"):
                monitor(root, output, duration=1, poll=0.1, input_trace=pinned)
            status = json.loads((output / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(status["last_input"]["input_id"], "2000:1")
            self.assertEqual(status["performance"]["trace_run_started"], 99)
            self.assertIsNone(status["performance"]["traced_inter_input"])

    def test_sequence_loss_and_runner_report_fallback_both_mark_incomplete_coverage(self):
        coverage = FeedCoverage()
        coverage.observe({"observer_run": "replay", "feed_sequence": 1})
        coverage.observe({"observer_run": "replay", "feed_sequence": 3, "time": 10})
        gap = coverage.status({})["gap"]
        self.assertEqual((gap["first_missing"], gap["last_missing"]), (2, 2))
        coverage.observe({"observer_run": "new-run", "feed_sequence": 1})
        self.assertIsNone(coverage.status({})["gap"])
        report = {"run_id": "writer-failed", "gap": {"kind": "observer_gap", "reason": "PermissionError"}}
        self.assertEqual(coverage.status(report)["gap"], report["gap"])

    def test_feed_holds_a_slot_for_the_input_and_its_first_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            feed = ObserverFeed(directory)
            try:
                with patch.object(feed.queue, "qsize", return_value=feed.queue.maxsize - 2):
                    self.assertTrue(feed.permit_input("army order", 17))
                with patch.object(feed.queue, "qsize", return_value=feed.queue.maxsize - 1):
                    self.assertFalse(feed.permit_input("army order", 17))
                blocked = feed.status()["gap"]["latest_by_kind"]["blocked_input"]
                self.assertEqual((blocked["phase"], blocked["frame"]), ("army order", 17))
            finally:
                self.assertTrue(feed.close())

    def test_failed_receipt_write_is_visible_even_without_a_feed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            feed = ObserverFeed(root / ".tmp" / "observer-feed")
            output = root / "watcher"
            output.mkdir()
            with patch.object(feed, "_append", side_effect=PermissionError("test writer failure")):
                self.assertTrue(feed.event("progress", at=105, id="battle:verification", verified=True, frame=17))
                self.assertTrue(feed.close())
            self.assertFalse(feed.events.exists())
            atomic_json(root / "report.json", {"observer": feed.status(), "state": "stopped"})
            with patch("observe_runner.time.monotonic", side_effect=[10, 10, 12]), patch("observe_runner.time.sleep"):
                monitor(root, output, duration=1, poll=0.1)
            current = json.loads((output / "current.json").read_text(encoding="utf-8"))
            gap = current["observer_coverage"]["gap"]
            self.assertEqual(gap["reason"], "PermissionError")
            self.assertEqual(gap["latest_by_kind"]["progress"]["id"], "battle:verification")
            self.assertIsNone(current["last_input"])

    def test_writer_failure_remains_visible_through_runner_report(self):
        with tempfile.TemporaryDirectory() as directory:
            feed = ObserverFeed(directory)
            with patch.object(feed, "_append", side_effect=PermissionError("fixture denied writes")):
                self.assertTrue(feed.event("progress", id="receipt-1", verified=True))
                self.assertTrue(feed.close())
            self.assertFalse(feed.events.exists())
            gap = feed.status()["gap"]
            self.assertEqual(gap["reason"], "PermissionError")
            self.assertEqual(gap["counts"], {"progress": 1})
            self.assertEqual(gap["latest_by_kind"]["progress"]["id"], "receipt-1")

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

    def test_observer_drains_the_previous_feed_in_sequence_before_a_rotated_feed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            previous = path.with_suffix(".previous.jsonl")
            tail = LineTail(path, previous=previous)
            coverage = FeedCoverage()

            def event(sequence):
                return (json.dumps({"observer_run": "live", "feed_sequence": sequence}) + "\n").encode()

            path.write_bytes(event(33))
            for line in tail.read():
                coverage.observe(json.loads(line))
            with path.open("ab") as stream:
                stream.write(event(34))
            path.replace(previous)
            path.write_bytes(event(35))
            for line in tail.read() + tail.read():
                coverage.observe(json.loads(line))

            self.assertEqual(coverage.sequence, 35)
            self.assertIsNone(coverage.gap)
            self.assertEqual(tail.read(), [])


if __name__ == "__main__":
    unittest.main()
