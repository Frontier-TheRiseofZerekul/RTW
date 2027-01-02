"""Read a sweeper's existing status, frames and optional action trace. Never drives Android."""

import argparse
from collections import OrderedDict, deque
from datetime import datetime, timezone
import hashlib
import json
from os import fstat
from pathlib import Path
import re
import time

import cv2
import numpy as np


class LineTail:
    def __init__(self, path, initial_bytes=None, previous=None):
        self.path = path
        self.initial_bytes = initial_bytes
        self.previous = previous
        self.identity = None
        self.position = 0

    def read_complete(self, stream):
        stream.seek(self.position)
        data = stream.read(64 * 1024)
        complete_end = data.rfind(b"\n") + 1
        self.position += complete_end
        return data[:complete_end].decode("utf-8", errors="replace").splitlines()

    def read(self):
        try:
            with self.path.open("rb") as stream:
                stat = fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if self.identity is not None and identity != self.identity and self.previous is not None:
                    try:
                        with self.previous.open("rb") as rotated:
                            old = fstat(rotated.fileno())
                            if (old.st_dev, old.st_ino) == self.identity and self.position < old.st_size:
                                if lines := self.read_complete(rotated):
                                    return lines
                    except FileNotFoundError:
                        pass
                if self.identity != identity or stat.st_size < self.position:
                    initial = self.initial_bytes if self.identity is None else None
                    self.position = max(0, stat.st_size - initial) if initial is not None else 0
                    self.identity = identity
                    stream.seek(self.position)
                    if self.position:
                        stream.readline()
                        self.position = stream.tell()
                return self.read_complete(stream)
        except OSError:
            return []


MAINTENANCE_SCENES = {
    "apothecary": "apothecary", "treatment speed+": "apothecary",
    "barracks": "barracks", "conscript": "barracks",
}


class TraceReview:
    """Flag hypotheses only when backed by an ordered, time-stamped action trace."""

    def __init__(self):
        self.transitions = deque(maxlen=5)
        self.last_frame = None
        self.pending_input = None
        self.previous_unchanged = None
        self.last_action = None
        self.maintenance_visit = None
        self.recent_visits = deque(maxlen=8)
        self.progress_ids = deque(maxlen=128)
        self.recent_actions = deque(maxlen=6)
        self.last_cycle = None
        self.first_observed = None
        self.last_refresh = None
        self.alerted_idle_since = None

    def no_input_finding(self, at, *, running):
        if not running or self.first_observed is None:
            return None
        last_input = self.last_action["time"] if self.last_action else self.first_observed
        anchor = max(last_input, self.last_refresh or last_input)
        if at - anchor < 10 or self.alerted_idle_since == anchor:
            return None
        self.alerted_idle_since = anchor
        return {"kind": "no_input_or_workflow_recheck", "seconds": round(at - last_input, 2),
                "phase": self.last_action.get("phase") if self.last_action else None,
                "scene": self.last_frame[0] if self.last_frame else None,
                "last_input_id": self.last_action.get("input_id") if self.last_action else None}

    @staticmethod
    def input_position(value):
        if isinstance(value, (tuple, list)):
            return tuple(TraceReview.input_position(item) for item in value)
        return round(value, 2) if type(value) is float else value

    def check_repeated_actions(self, at, event, action):
        key = event.get("phase"), action
        self.recent_actions.append((at, key, event.get("input_id")))
        recent = list(self.recent_actions)
        keys = [entry[1] for entry in recent]
        if len(keys) >= 4 and keys[-4] == keys[-2] and keys[-3] == keys[-1] and keys[-2] != keys[-1]:
            start = recent[-4][0]
            pattern = ("alternating", *sorted(keys[-2:], key=repr))
        elif len(keys) >= 3 and keys[-3:] == [key, key, key]:
            start = recent[-3][0]
            pattern = ("repeated", key)
        else:
            return None
        if at - start > 30 or self.last_cycle == pattern:
            return None
        self.last_cycle = pattern
        return {"kind": "repeated_inputs_without_verified_progress", "pattern": pattern[0],
                "phase": key[0], "seconds": round(at - start, 2),
                "input_ids": [entry[2] for entry in recent if entry[0] >= start]}

    def observe_visit(self, scene, at):
        family = MAINTENANCE_SCENES.get(scene.lower())
        visit = self.maintenance_visit
        if visit and family == visit["building"]:
            return []
        issues = []
        if visit:
            if not visit["attempted"] and not visit["verified"]:
                issue = {"kind": "no_submission_observed_on_maintenance_visit", "building": visit["building"],
                         "seconds": round(at - visit["entered"], 2), "reason": visit["reason"]}
                issues.append(issue)
                self.recent_visits.append((at, visit["building"]))
                earlier = [moment for moment, building in self.recent_visits
                           if building == visit["building"] and at - moment <= 90]
                if len(earlier) >= 2:
                    issues.append({"kind": "repeated_maintenance_visits_without_observed_submission",
                                   "building": visit["building"], "visits": len(earlier),
                                   "elapsed_seconds": round(at - earlier[0], 2)})
            elif visit["attempted"] and not visit["verified"]:
                issues.append({"kind": "maintenance_submission_without_observed_receipt",
                               "building": visit["building"], "seconds": round(at - visit["entered"], 2),
                               "reason": visit["reason"]})
            self.maintenance_visit = None
        if family:
            self.maintenance_visit = {"building": family, "entered": at, "attempted": False,
                                      "verified": False, "reason": None}
        return issues

    def observe(self, event):
        kind = event.get("kind")
        at = event.get("time")
        if not isinstance(at, (float, int)):
            return []
        if self.first_observed is None:
            self.first_observed = at
        if kind in ("workflow_check_started", "workflow_refresh"):
            started = event.get("started_at")
            if not isinstance(started, (int, float)) or not 0 <= started <= at:
                started = at
            self.last_refresh = max(self.last_refresh or started, started)
            return []
        if kind in ("progress", "maintenance_observation"):
            identity = event.get("id")
            verified_progress = (kind == "progress" and event.get("verified") is True
                                 and isinstance(identity, str) and identity not in self.progress_ids)
            if self.maintenance_visit:
                if verified_progress and identity.startswith("maintenance:"):
                    self.maintenance_visit["verified"] = True
                if event.get("reason"):
                    self.maintenance_visit["reason"] = event["reason"]
            if verified_progress:
                self.progress_ids.append(identity)
                self.transitions.clear()
                self.previous_unchanged = None
                self.recent_actions.clear()
                self.last_cycle = None
            return []
        if kind == "input":
            if self.maintenance_visit and event.get("mutation") is True:
                self.maintenance_visit["attempted"] = True
            action = (event.get("operation"), self.input_position(event.get("position", ())), event.get("label"))
            issues = []
            ready = event.get("ready_time")
            if isinstance(ready, (float, int)) and at - ready > 0.05:
                issues.append({"kind": "decision_to_input_over_50_ms", "phase": event.get("phase"),
                               "label": action[2], "elapsed_ms": round((at - ready) * 1000, 1)})
            previous = self.last_action
            phase = event.get("phase")
            if (previous and phase and previous.get("phase") == phase and event.get("waiting") is False
                    and previous.get("waiting") is False and at - previous["time"] >= 8):
                issues.append({"kind": "long_gap_between_observed_inputs", "phase": phase,
                               "elapsed_seconds": round(at - previous["time"], 2)})
            self.pending_input = at, action, self.last_frame
            self.last_action = event
            repeat = self.check_repeated_actions(at, event, action)
            if repeat:
                issues.append(repeat)
            return issues
        if kind != "frame":
            return []
        scene, fingerprint = event.get("scene"), event.get("fingerprint")
        if not isinstance(scene, str) or not isinstance(fingerprint, str):
            return []

        issues = self.observe_visit(scene, at)
        if not self.transitions or self.transitions[-1][1] != scene:
            self.transitions.append((at, scene))
            if len(self.transitions) == 5:
                started = self.transitions[0][0]
                names = [name.lower() for _, name in self.transitions]
                if at - started <= 45 and names[0] != names[1] and names == [names[0], names[1], names[0], names[1], names[0]]:
                    issues.append({"kind": "repeated_screen_transition", "scenes": names,
                                   "elapsed_seconds": round(at - started, 2)})
        if self.pending_input is not None:
            sent, action, previous_frame = self.pending_input
            if sent <= at and previous_frame != (scene, fingerprint):
                self.previous_unchanged = None
                self.pending_input = None
            elif sent <= at and at - sent >= 1.5:
                unchanged = at, action, scene
                previous = self.previous_unchanged
                if previous and previous[1:] == unchanged[1:] and at - previous[0] <= 20:
                    issues.append({"kind": "repeated_input_without_observed_change", "scene": scene,
                                   "operation": action[0], "label": action[2], "seconds_since_tap": round(at - sent, 2)})
                self.previous_unchanged = unchanged
                self.pending_input = None
        self.last_frame = (scene, fingerprint)
        return issues


def summarize_times(samples):
    ordered = sorted(samples)
    if not ordered:
        return None
    count = len(ordered)
    return {"samples": count, "p50_ms": round(ordered[(count - 1) // 2], 2),
            "p95_ms": round(ordered[(count * 95 + 99) // 100 - 1], 2),
            "over_50_ms": sum(value > 50 for value in ordered), "over_1500_ms": sum(value > 1500 for value in ordered)}


class EligibleIdle:
    """Accumulate only intervals covered by fresh, verified eligibility evidence."""

    def __init__(self):
        self.observed = False
        self.start = None
        self.until = 0
        self.idle_since = None
        self.total = 0.0
        self.last_at = 0
        self.progress_ids = deque(maxlen=128)

    def observation(self, event):
        kind, at = event.get("kind"), event.get("time")
        if not isinstance(at, (int, float)) or at < self.last_at:
            return
        if kind == "readiness":
            count, until = event.get("eligible_count"), event.get("valid_until")
            if event.get("verified") is not True or type(count) is not int or count < 0:
                return
            self.advance(at)
            self.observed = True
            self.last_at = at
            if count > 0 and isinstance(until, (float, int)) and until > at:
                self.start, self.until = at, until
                if self.idle_since is None:
                    self.idle_since = at
            else:
                self.start = self.idle_since = None
        elif kind == "progress":
            identity = event.get("id")
            if event.get("verified") is True and isinstance(identity, str) and identity not in self.progress_ids:
                self.advance(at)
                self.last_at = at
                self.progress_ids.append(identity)
                if self.start is not None:
                    self.idle_since = at
        elif kind == "observer_gap" or (kind == "input" and event.get("mutation") is True):
            # Readiness proof ends when coverage or the current game state changes.
            self.advance(at)
            self.last_at = at
            self.start = self.idle_since = None

    def advance(self, at):
        if self.start is not None:
            self.total += max(0, min(at, self.until) - self.start)
            self.start = at if at < self.until else None
            if self.start is None:
                self.idle_since = None

    def snapshot(self, now):
        if not self.observed:
            return None
        ongoing = max(0, min(now, self.until) - self.start) if self.start is not None else 0
        eligible_now = self.start is not None and now < self.until
        return {"seconds": round(self.total + ongoing, 2), "eligible_now": eligible_now,
                "continuous_without_progress_seconds": round(max(0, now - self.idle_since), 2)
                if eligible_now else None}


class InputTraceReview:
    """Use the runner's pre-input capture fingerprints without inferring Android success."""

    def __init__(self):
        self.last = None
        self.maintenance = []
        self.gesture_count = 0
        self.gesture_started = None
        self.input_gaps = deque(maxlen=512)
        self.dispatch = {}
        self.run_started = None

    def observe(self, event):
        if not isinstance(event.get("at"), (int, float)) or not isinstance(event.get("action"), str):
            return []
        at, phase = event["at"], event.get("phase")
        frame = event.get("frame")
        last_frame = self.last.get("frame") if self.last else None
        if self.last and type(frame) is int and type(last_frame) is int and frame < last_frame:
            self.last = None
            self.maintenance.clear()
            self.input_gaps.clear()
            self.dispatch.clear()
        if self.last is None:
            self.run_started = at
        result = event.get("result")
        dispatch = event.get("dispatch_ms")
        if isinstance(dispatch, (float, int)) and dispatch >= 0:
            self.dispatch.setdefault(event["action"], deque(maxlen=512)).append(dispatch)
        issues = []
        if result != "sent":
            issues.append({"kind": "input_transport_failure", "phase": phase, "action": event["action"],
                           "result": result, "frame": event.get("frame")})
        if self.last:
            elapsed = at - self.last["at"]
            frame, previous_frame = event.get("frame"), self.last.get("frame")
            same_run = type(frame) is int and type(previous_frame) is int and frame >= previous_frame and elapsed >= 0
            if same_run:
                self.input_gaps.append(elapsed * 1000)
            same_phase = same_run and phase is not None and phase == self.last.get("phase")
            same_action = event["action"] == self.last["action"] and event.get("args") == self.last.get("args")
            if same_phase and same_action and 0 <= elapsed <= 6:
                self.gesture_count += 1
            else:
                self.gesture_count, self.gesture_started = 1, at
            if self.gesture_count in (3, 5) and event["action"] == "swipe":
                issues.append({"kind": "repeated_same_direction_swipe", "phase": phase,
                               "count": self.gesture_count, "since": self.gesture_started,
                               "elapsed_seconds": round(at - self.gesture_started, 2)})
            same_capture = event.get("fingerprint") and event.get("fingerprint") == self.last.get("fingerprint")
            if (same_phase and same_capture and 0 <= elapsed <= 20 and event["action"] == self.last["action"]
                    and event.get("args") == self.last.get("args")):
                issues.append({"kind": "repeated_input_on_matching_pre_input_frame", "phase": phase,
                               "action": event["action"], "args": event.get("args"), "elapsed_seconds": round(elapsed, 2)})
            if same_phase and elapsed >= 6:
                issues.append({"kind": "long_gap_between_observed_inputs", "phase": phase,
                               "elapsed_seconds": round(elapsed, 2), "previous_frame": self.last.get("frame"),
                               "next_frame": event.get("frame")})
        else:
            self.gesture_count, self.gesture_started = 1, at
        if phase and phase.startswith("maintenance"):
            self.maintenance.append(event)
            self.maintenance = self.maintenance[-30:]
        elif self.maintenance:
            issues.append({"kind": "maintenance_input_span", "inputs": len(self.maintenance),
                           "first_at": self.maintenance[0]["at"], "last_at": self.maintenance[-1]["at"],
                           "subsequent_phase": phase, "verified_screen_or_submission": None})
            self.maintenance.clear()
        self.last = event
        return issues


def changed_file(path, known):
    try:
        stat = path.stat()
        stamp = stat.st_mtime_ns, stat.st_size
        if stamp != known:
            return stamp, path.read_bytes()
    except OSError:
        return known, None
    return known, None


def replace_observation(temp, path):
    """Allow a concurrent Windows reader to close a briefly shared output."""
    for delay in (0.01, 0.03, 0.06):
        try:
            temp.replace(path)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    temp.replace(path)


def atomic_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    replace_observation(temp, path)


class FrameRing:
    def __init__(self, output):
        self.output = output
        self.frames = deque(maxlen=24)
        self.total = 0

    def add(self, raw, timestamp, *, exact_hash=None):
        frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return None
        tiny = cv2.resize(frame, (32, 18), interpolation=cv2.INTER_AREA)
        fingerprint = hashlib.blake2s((tiny // 16).tobytes(), digest_size=8).hexdigest()
        previous = self.frames[-1] if self.frames else None
        same_image = previous and (previous["sha256"] == exact_hash if exact_hash else previous["fingerprint"] == fingerprint)
        if not same_image:
            thumb = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
            encoded, jpg = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 72])
            if not encoded:
                return None
            path = self.output / f"frame-{self.total % 24:02}.jpg"
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(jpg.tobytes())
            replace_observation(tmp, path)
            when = datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="milliseconds")
            self.frames.append({"source_at": when, "file": path.name, "fingerprint": fingerprint, "sha256": exact_hash})
            self.total += 1
        return self.frames[-1]


def traced_frame(directory, event):
    """Join a retained frame only when the producer supplies the exact JPEG hash."""
    filename, digest = event.get("image"), event.get("image_sha256")
    if not isinstance(filename, str) or not re.fullmatch(r"frame-[0-9]{2}\.jpg", filename):
        return None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    try:
        raw = (directory / filename).read_bytes()
    except OSError:
        return None
    return raw if hashlib.sha256(raw).hexdigest() == digest else None


class FeedCoverage:
    def __init__(self):
        self.run_id = None
        self.sequence = None
        self.gap = None
        self.last_contiguous_input = None

    def observe(self, event):
        run_id, sequence = event.get("observer_run"), event.get("feed_sequence")
        if not isinstance(run_id, str) or type(sequence) is not int:
            return
        if run_id != self.run_id:
            self.run_id, self.sequence, self.gap = run_id, None, None
            self.last_contiguous_input = None
        if event.get("kind") == "observer_gap":
            self.gap = event
        elif self.sequence is not None and sequence != self.sequence + 1 and self.gap is None:
            self.gap = {"kind": "observer_gap", "time": event.get("time"), "reason": "trace sequence discontinuity",
                        "previous_sequence": self.sequence, "observed_sequence": sequence}
            if sequence > self.sequence + 1:
                self.gap.update(first_missing=self.sequence + 1, last_missing=sequence - 1)
        self.sequence = max(sequence, self.sequence or 0)
        if self.gap is None and event.get("kind") == "input":
            self.last_contiguous_input = event

    def status(self, report):
        report_run = report.get("run_id")
        if self.gap is None and report.get("gap") and report_run != self.run_id:
            return {"run_id": report_run, "last_sequence": None, "gap": report["gap"]}
        return {"run_id": self.run_id or report_run, "last_sequence": self.sequence,
                "gap": self.gap or report.get("gap")}

    def input_before_gap(self, status):
        action = self.last_contiguous_input
        gap = status["gap"]
        if gap is None or action is None or action["observer_run"] != status["run_id"]:
            return None
        first_missing = gap.get("first_missing")
        if type(first_missing) is int and action["feed_sequence"] >= first_missing:
            return None
        return action


CLIP_FINDINGS = {
    "no_input_or_workflow_recheck", "repeated_inputs_without_verified_progress",
    "repeated_screen_transition", "repeated_input_without_observed_change",
    "no_submission_observed_on_maintenance_visit", "maintenance_submission_without_observed_receipt",
    "unexpected_runner_identity",
}


def retain_finding(output, frames, issue, slot):
    """Preserve up to three recent thumbnails and their timestamps per finding."""
    manifest = f"finding-{slot}.json"
    retained = []
    for index, frame in enumerate(list(frames.frames)[-3:]):
        try:
            raw = (output / frame["file"]).read_bytes()
        except FileNotFoundError:
            continue
        name = f"finding-{slot}-frame-{index}.jpg"
        target = output / name
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(raw)
        replace_observation(temporary, target)
        retained.append({**frame, "file": name, "thumbnail_sha256": hashlib.sha256(raw).hexdigest()})
    atomic_json(output / manifest, {"finding": issue, "screenshots": retained})
    return manifest


def monitor(root, output, duration, poll, *, expected_build=None, expected_plan=None, input_trace=None,
            not_before=None):
    report_path, snapshot = root / "report.json", root / "latest.jpg"
    feed_dir = root / ".tmp" / "observer-feed"
    trace = LineTail(feed_dir / "events.jsonl", initial_bytes=32768, previous=feed_dir / "events.previous.jsonl")
    input_path = input_trace or root / ".tmp" / "live-inputs.jsonl"
    direct = LineTail(input_path, initial_bytes=32768, previous=input_path.with_suffix(input_path.suffix + ".1"))
    logs = LineTail(root / "sweeper.log", initial_bytes=8192)
    summary_stamp = image_stamp = maintenance_stamp = None
    report, maintenance, stage_times = {}, {}, {}
    frames = FrameRing(output)
    findings, activity = deque(maxlen=30), deque(maxlen=80)
    scanner, direct_scanner = TraceReview(), InputTraceReview()
    eligible_idle = EligibleIdle()
    idle_snapshot = None
    coverage = FeedCoverage()
    reported_observer = {}
    detailed_timing = {}
    capture_index = OrderedDict()
    clip_index = 0
    identity_mismatch = None
    trace_epoch = None

    def publish(issue, at):
        nonlocal clip_index
        issue = {**issue, "at": at}
        if issue["kind"] in CLIP_FINDINGS:
            issue["clip"] = retain_finding(output, frames, issue, clip_index % 6)
            clip_index += 1
        findings.append(issue)
        print("FINDING", json.dumps(issue), flush=True)

    def observed_during_watch(at):
        return not_before is None or isinstance(at, (int, float)) and at >= not_before

    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        changed = False
        stamp, raw = changed_file(report_path, summary_stamp)
        if raw is not None:
            try:
                data = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            else:
                summary_stamp = stamp
                epoch = data.get("trace_epoch")
                started = epoch / 1_000_000 if type(epoch) is int else None
                if observed_during_watch(started):
                    scheduler, timing = data.get("scheduler") or {}, data.get("timings") or {}
                    reported_observer = data.get("observer") or {}
                    build = (data.get("runner_source") or {}).get("git_revision")
                    effective_plan = data.get("effective_plan_revision")
                    if type(epoch) is int and epoch != trace_epoch:
                        trace_epoch = epoch
                        direct_scanner = InputTraceReview()
                    report = {"updated": data.get("updated"), "state": data.get("state"),
                              "phase": scheduler.get("phase"), "watchdog": scheduler.get("last_watchdog"),
                              "pending": bool(data.get("pending_dispatch")), "active": data.get("confirmed_concurrency"),
                              "verified_sweeps": data.get("sweeps_total"), "captures": timing.get("captures"),
                              "ocr_calls": timing.get("ocr_calls"), "build": build, "effective_plan": effective_plan}
                    mismatches = {field: {"expected": expected, "observed": seen} for field, expected, seen in
                                  (("build", expected_build, build), ("plan", expected_plan, effective_plan))
                                  if expected and seen != expected}
                    if mismatches and mismatches != identity_mismatch:
                        publish({"kind": "unexpected_runner_identity", "identity": mismatches}, data.get("updated"))
                    identity_mismatch = mismatches
                    stage_times = {key: timing.get(key) for key in ("capture_transport", "capture_decode",
                                                                   "screen_observation", "decision_ready_to_input",
                                                                   "screen_observation_timeout", "screen_phases",
                                                                   "inter_input", "ocr_seconds")}
                    print("STATUS", json.dumps(report), flush=True)
                    changed = True

        stamp, raw = changed_file(root / "maintenance_receipts.json", maintenance_stamp)
        if raw is not None:
            try:
                data = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            else:
                maintenance_stamp = stamp
                schedule = data.get("schedule") or {}
                maintenance = {"pending": bool(data.get("pending")),
                               "verified_receipts": [{"kind": entry.get("kind"), "at": entry.get("verified_at")}
                                                     for entry in data.get("receipts", [])[-12:]
                                                     if entry.get("verified_ui") is True],
                               "last_schedule": {kind: [{"at": task.get("at"), "reason": task.get("reason")}
                                                        for task in tasks.values()]
                                                 for kind, tasks in schedule.get("entries", {}).items()}}
                print("MAINTENANCE", json.dumps(maintenance), flush=True)
                changed = True

        for line in logs.read():
            activity.append(line)
            changed = True

        stamp, raw = changed_file(snapshot, image_stamp)
        if raw is not None and raw.endswith(b"\xff\xd9"):
            image_stamp = stamp
            if observed_during_watch(stamp[0] / 1e9) and frames.add(raw, stamp[0] / 1e9):
                changed = True

        for line in trace.read():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or not observed_during_watch(event.get("time")):
                continue
            previous_run = coverage.run_id
            coverage.observe(event)
            if previous_run != coverage.run_id:
                scanner = TraceReview()
                eligible_idle = EligibleIdle()
                capture_index.clear()
            if event.get("kind") == "frame" and isinstance(event.get("time"), (int, float)):
                image = traced_frame(feed_dir, event)
                sequence = event.get("seq")
                thumbnail = frames.add(image, event["time"], exact_hash=event.get("image_sha256")) if image else None
                if type(sequence) is int:
                    previous = capture_index.get(sequence)
                    if previous and previous["at"] == event["time"] and not thumbnail:
                        thumbnail = previous["thumbnail"]
                    capture_index[sequence] = {"seq": sequence, "at": event["time"], "scene": event.get("scene"),
                                               "fingerprint": event.get("fingerprint"), "thumbnail": thumbnail,
                                               "after_input": event.get("after_input")}
                    capture_index.move_to_end(sequence)
                    if len(capture_index) > 48:
                        capture_index.popitem(last=False)
            eligible_idle.observation(event)
            stage, duration_ms = event.get("stage"), event.get("elapsed_ms")
            if (event.get("kind") == "timing" and stage in (
                    "capture", "ocr", "classification", "decision", "transition", "game_wait"
            ) and isinstance(duration_ms, (int, float)) and duration_ms >= 0):
                detailed_timing.setdefault(stage, deque(maxlen=512)).append(duration_ms)
            for issue in scanner.observe(event):
                publish(issue, event.get("time"))
            changed = True

        for line in direct.read() if trace_epoch is not None or input_trace is None else ():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or not observed_during_watch(event.get("at")):
                continue
            if trace_epoch is not None:
                input_id = event.get("input_id")
                if not isinstance(input_id, str) or input_id.partition(":")[0] != str(trace_epoch):
                    continue
            for issue in direct_scanner.observe(event):
                publish(issue, event.get("at"))
            changed = True

        observer_status = coverage.status(reported_observer)
        gap = observer_status["gap"]
        if gap:
            eligible_idle.observation(gap)
        now = time.time()
        state = report.get("state") or ""
        running = (bool(state) and not state.lower().startswith(("stopped", "paused", "invalid plan"))
                   and reported_observer.get("run_id") == coverage.run_id and coverage.run_id is not None
                   and not gap)
        idle_finding = scanner.no_input_finding(now, running=running)
        if idle_finding:
            publish(idle_finding, now)
            changed = True
        next_idle_snapshot = eligible_idle.snapshot(now)
        if changed or next_idle_snapshot != idle_snapshot:
            idle_snapshot = next_idle_snapshot
            last_input = direct_scanner.last
            if scanner.last_action and (not last_input or scanner.last_action["time"] > last_input["at"]):
                last_input = scanner.last_action
            previous_input = coverage.input_before_gap(observer_status)
            if gap:
                last_input = None
            frame_id = last_input.get("frame_id", last_input.get("frame")) if last_input else None
            input_at = last_input.get("at", last_input.get("time")) if last_input else None
            input_id = last_input.get("input_id") if last_input else None
            before_input = capture_index.get(frame_id)
            if before_input and not 0 <= input_at - before_input["at"] <= 30:
                before_input = None
            if before_input and before_input["thumbnail"] not in frames.frames:
                before_input = {**before_input, "thumbnail": None}
            after_input = next((frame for frame in capture_index.values()
                                if input_id and frame["after_input"] == input_id), None)
            if after_input and after_input["thumbnail"] not in frames.frames:
                after_input = {**after_input, "thumbnail": None}
            atomic_json(output / "current.json", {"report": report, "maintenance": maintenance, "screenshots": list(frames.frames),
                                                   "recent_log": list(activity), "findings": list(findings),
                                                   "action_trace_available": trace.identity is not None or direct_scanner.last is not None,
                                                   "scene_trace_available": trace.identity is not None,
                                                   "observer_coverage": observer_status,
                                                   "performance": {"runner": stage_times, "trace_run_started": direct_scanner.run_started,
                                                                   "traced_inter_input": summarize_times(direct_scanner.input_gaps),
                                                                   "traced_dispatch_ms": {action: summarize_times(times)
                                                                                          for action, times in direct_scanner.dispatch.items()},
                                                                   "verified_eligible_idle": idle_snapshot,
                                                                   "traced_stages": {stage: summarize_times(times)
                                                                                     for stage, times in detailed_timing.items()}},
                                                   "last_input": last_input, "last_recorded_input": previous_input,
                                                   "input_capture": before_input,
                                                   "first_capture_after_input": after_input})
        time.sleep(poll)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", type=Path, help="The existing sweeper directory")
    parser.add_argument("output", type=Path, help="A separate local directory for rolling evidence")
    parser.add_argument("--seconds", type=float, default=300)
    parser.add_argument("--poll", type=float, default=0.75)
    parser.add_argument("--expected-build", help="Git revision approved for this observation")
    parser.add_argument("--expected-plan", help="Effective plan revision approved for this observation")
    parser.add_argument("--input-trace", type=Path, help="The runner's input timing file, relative to the runner directory or absolute")
    parser.add_argument("--not-before", type=float, help="Unix timestamp recorded before launching a new runner")
    args = parser.parse_args()
    runner, output = args.runner.resolve(), args.output.resolve()
    if not runner.is_dir() or runner == output or runner in output.parents or output in runner.parents:
        parser.error("Use an existing runner directory and a separate evidence directory")
    if args.seconds <= 0 or args.poll < 0.25:
        parser.error("Duration must be positive and polling must be at least 250 ms")
    output.mkdir(parents=True, exist_ok=True)
    input_trace = (runner / args.input_trace).resolve() if args.input_trace is not None else None
    monitor(runner, output, args.seconds, args.poll, expected_build=args.expected_build,
            expected_plan=args.expected_plan, input_trace=input_trace, not_before=args.not_before)


if __name__ == "__main__":
    main()
