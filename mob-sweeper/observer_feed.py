"""Optional bounded feed for an observer. It accepts only frames already captured by the runner."""

from collections import OrderedDict
from hashlib import blake2s, sha256
import json
from pathlib import Path
from queue import Full, Queue
from threading import Thread
from time import time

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
        self.dropped = 0
        self.worker.start()

    def _put(self, task):
        try:
            self.queue.put_nowait(task)
        except Full:
            self.dropped += 1
            return False
        return True

    def capture(self, sequence, frame, *, at=None, scene=None, after_input=None):
        """Queue a reference to an immutable capture. All resizing, encoding and I/O run off-thread."""
        return self._put(("capture", sequence, frame, time() if at is None else at, scene, after_input))

    def scene(self, sequence, label, *, at=None):
        """Bind an already recognized scene to the capture that supplied the evidence."""
        return self._put(("scene", sequence, label, time() if at is None else at))

    def event(self, kind, *, at=None, **evidence):
        return self._put(("event", {"kind": kind, "time": time() if at is None else at, **evidence}))

    def close(self):
        """Flush a normal runner exit. No detach, capture, or retry is performed."""
        try:
            self.queue.put(None, timeout=0.5)
        except Full:
            return False
        self.worker.join(timeout=1.0)
        return not self.worker.is_alive()

    def _append(self, event):
        if self.events.exists() and self.events.stat().st_size >= 256 * 1024:
            self.events.replace(self.events.with_suffix(".previous.jsonl"))
        with self.events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, separators=(",", ":")) + "\n")

    def _capture(self, sequence, frame, at, scene, after_input):
        tiny = cv2.resize(frame, (32, 18), interpolation=cv2.INTER_AREA)
        fingerprint = blake2s((tiny // 16).tobytes(), digest_size=8).hexdigest()
        thumb = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
        ok, compressed = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            return
        raw = compressed.tobytes()
        image = self.directory / f"frame-{self.next_image:02}.jpg"
        self.next_image = (self.next_image + 1) % 24
        temp = image.with_suffix(".tmp")
        temp.write_bytes(raw)
        temp.replace(image)
        row = {"kind": "frame", "time": at, "seq": sequence, "scene": scene, "fingerprint": fingerprint,
               "image": image.name, "image_sha256": sha256(raw).hexdigest(), "dropped_total": self.dropped,
               "after_input": after_input}
        self.frames[sequence] = row
        if len(self.frames) > 24:
            self.frames.popitem(last=False)
        self._append(row)

    def _write(self):
        while (task := self.queue.get()) is not None:
            try:
                kind, *args = task
                if kind == "capture":
                    self._capture(*args)
                elif kind == "scene":
                    sequence, scene, at = args
                    if sequence in self.frames:
                        self._append({**self.frames[sequence], "scene": scene, "recognized_at": at})
                else:
                    self._append(args[0])
            except (OSError, TypeError, ValueError, cv2.error):
                self.dropped += 1
