"""Optional bounded feed for an observer. It accepts only frames already captured by the runner."""

from collections import OrderedDict
from hashlib import blake2s, sha256
from itertools import count
import json
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, Thread
from time import time
from uuid import uuid4

import cv2


class ObserverFeed:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.events = self.directory / "events.jsonl"
        self.queue = Queue(maxsize=8)
        self.worker = Thread(target=self._write, name="rtw-observer-feed", daemon=True)
        self.frames = OrderedDict()
        self.next_image = 0
        self.run_id = uuid4().hex
        self.sequences = count(1)
        self.gap = None
        self.gap_lock = Lock()
        self.reported_drops = 0
        self.worker.start()

    def status(self):
        with self.gap_lock:
            return {"run_id": self.run_id, "gap": self.gap}

    def _drop(self, sequence, evidence, reason):
        with self.gap_lock:
            gap = self.gap or {"kind": "observer_gap", "time": time(), "first_missing": sequence,
                               "reason": reason, "dropped_total": 0, "counts": {}, "latest_by_kind": {}}
            kind = evidence.get("kind")
            if kind not in ("input", "frame", "scene", "progress", "readiness", "maintenance_observation",
                            "timing", "blocked_input", "shutdown"):
                kind = "event"
            counts = {**gap["counts"], kind: gap["counts"].get(kind, 0) + 1}
            latest = gap["latest_by_kind"]
            if sequence > latest.get(kind, {}).get("feed_sequence", 0):
                latest = {**latest, kind: {**evidence, "feed_sequence": sequence}}
            self.gap = {**gap, "last_missing": max(sequence, gap.get("last_missing", sequence)),
                        "first_missing": min(sequence, gap["first_missing"]), "dropped_total": gap["dropped_total"] + 1,
                        "counts": counts, "latest_by_kind": latest}

    def permit_input(self, phase, frame):
        if self.gap is not None:
            return False
        if self.worker.is_alive() and self.queue.qsize() <= self.queue.maxsize - 2:
            # Leave room for both the input and its first post-input capture.
            return True
        reason = "insufficient queue capacity" if self.worker.is_alive() else "observer writer unavailable"
        self._drop(next(self.sequences), {"kind": "blocked_input", "phase": phase, "frame": frame}, reason)
        return False

    def _put(self, task, evidence):
        sequence = next(self.sequences)
        if self.gap is not None:
            self._drop(sequence, evidence, "feed already incomplete")
            return False
        try:
            self.queue.put_nowait((sequence, task, evidence))
        except Full:
            self._drop(sequence, evidence, "queue full")
            return False
        return True

    def capture(self, sequence, frame, *, at=None, scene=None, after_input=None, phase=None):
        """Queue a reference to an immutable capture. All resizing, encoding and I/O run off-thread."""
        observed_at = time() if at is None else at
        return self._put(("capture", sequence, frame, observed_at, scene, after_input),
                         {"kind": "frame", "frame": sequence, "after_input": after_input,
                          "phase": phase, "time": observed_at})

    def scene(self, sequence, label, *, at=None, phase=None):
        """Bind an already recognized scene to the capture that supplied the evidence."""
        observed_at = time() if at is None else at
        return self._put(("scene", sequence, label, observed_at),
                         {"kind": "scene", "frame": sequence, "scene": label, "phase": phase, "time": observed_at})

    def event(self, kind, *, at=None, **evidence):
        row = {"kind": kind, "time": time() if at is None else at, **evidence}
        return self._put(("event", row), row)

    def close(self):
        """Flush a normal runner exit. No detach, capture, or retry is performed."""
        if not self.worker.is_alive():
            return True
        try:
            self.queue.put(None, timeout=0.5)
        except Full:
            self._drop(next(self.sequences), {"kind": "shutdown"}, "queue did not drain at shutdown")
            return False
        self.worker.join(timeout=1.0)
        if self.worker.is_alive():
            self._drop(next(self.sequences), {"kind": "shutdown"}, "observer did not close")
            return False
        return True

    def _append(self, event, sequence):
        if self.events.exists() and self.events.stat().st_size >= 256 * 1024:
            self.events.replace(self.events.with_suffix(".previous.jsonl"))
        with self.events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**event, "observer_run": self.run_id, "feed_sequence": sequence},
                                    separators=(",", ":")) + "\n")

    def _capture(self, sequence, frame, at, scene, after_input):
        tiny = cv2.resize(frame, (32, 18), interpolation=cv2.INTER_AREA)
        fingerprint = blake2s((tiny // 16).tobytes(), digest_size=8).hexdigest()
        thumb = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
        ok, compressed = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            raise ValueError("Observer frame encoding failed")
        raw = compressed.tobytes()
        image = self.directory / f"frame-{self.next_image:02}.jpg"
        self.next_image = (self.next_image + 1) % 24
        temp = image.with_suffix(".tmp")
        temp.write_bytes(raw)
        temp.replace(image)
        row = {"kind": "frame", "time": at, "seq": sequence, "scene": scene, "fingerprint": fingerprint,
               "image": image.name, "image_sha256": sha256(raw).hexdigest(), "after_input": after_input}
        self.frames[sequence] = row
        if len(self.frames) > 24:
            self.frames.popitem(last=False)
        return row

    def _publish_gap(self):
        gap = self.gap
        if gap is None or gap["dropped_total"] == self.reported_drops:
            return
        try:
            self._append(gap, gap["last_missing"])
        except OSError:
            # The runner also reports the latched gap independently of the trace file.
            return
        self.reported_drops = gap["dropped_total"]

    def _write(self):
        while True:
            try:
                entry = self.queue.get(timeout=0.05)
            except Empty:
                self._publish_gap()
                continue
            if entry is None:
                self._publish_gap()
                return
            sequence, task, evidence = entry
            try:
                kind, *args = task
                if kind == "capture":
                    self._append(self._capture(*args), sequence)
                elif kind == "scene":
                    frame_id, scene, at = args
                    frame = self.frames.get(frame_id)
                    if frame is None:
                        raise ValueError("Scene frame unavailable")
                    self._append({**frame, "scene": scene, "recognized_at": at}, sequence)
                else:
                    self._append(args[0], sequence)
            except (OSError, TypeError, ValueError, cv2.error) as error:
                self._drop(sequence, evidence, type(error).__name__)
