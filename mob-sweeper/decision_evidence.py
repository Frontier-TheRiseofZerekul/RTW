"""Keep small, private replay bundles from the runner's existing captures."""

from collections import deque
from hashlib import sha256
import json
from pathlib import Path
from queue import Full, Queue
from threading import Lock, Thread
from zipfile import ZipFile

import cv2


MAX_FRAMES = 16
MAX_FRAME_BYTES = 112 * 1024 * 1024
MAX_ARCHIVE_BYTES = 24 * 1024 * 1024
MANIFEST_BYTES = 128 * 1024
MAX_EXAMINED_REGIONS = 8
MAX_ANNOTATED_FRAMES = 2
SLOTS = {"heal-refused", "training-refused", "maintenance-refused", "maintenance-submitted",
         "dispatch-refused", "dispatch-submitted", "outbound-refused", "navigation-refused", "recall-survey",
         "outfit-survey", "levy-entry", "fort-catalog", "fort-survey", "fort-targets", "fort-move-preview",
         "fort-transfer", "fort-transfer-receipt", "fort-transfer-conflict", "return-refused"}


def mark_examined_regions(image, frame, gate):
    """Render on a separate preview, with boxes in the recorded recognition viewport."""
    native_height, native_width = image.shape[:2]
    width = min(native_width, 720)
    height = max(1, round(native_height * width / native_width))
    preview = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    _, _, reference_width, reference_height = frame["viewport"]["recognition_px"]
    for label, left, top, right, bottom in gate["regions"]:
        p1 = round(left * width / reference_width), round(top * height / reference_height)
        p2 = (min(width - 1, round(right * width / reference_width) - 1),
              min(height - 1, round(bottom * height / reference_height) - 1))
        if p1[0] <= p2[0] and p1[1] <= p2[1]:
            cv2.rectangle(preview, p1, p2, (72, 94, 250), 2)
            cv2.putText(preview, label, (p1[0], max(13, p1[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX,
                        .36, (72, 94, 250), 1, cv2.LINE_AA)
    headline = f'{frame["frame"]}  {frame["first_unmet_gate"]}'
    cv2.putText(preview, headline, (8, max(13, height - 12)), cv2.FONT_HERSHEY_SIMPLEX,
                .43, (72, 94, 250), 1, cv2.LINE_AA)
    return preview


class DecisionEvidence:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.frames = deque()
        self.inputs = deque(maxlen=32)
        self.frame_bytes = 0
        self.anchor = None
        self.queue = Queue(maxsize=1)
        self.lock = Lock()
        self.latest = {}
        self.incomplete = 0
        self.last_unretained = None
        self.worker = Thread(target=self.write, name="rta-decision-evidence", daemon=True)
        self.worker.start()

    def capture(self, frame_id, image, recognition_shape, *, at, phase, after_input):
        """Retain a reference to the decoded native image, which the runner treats as immutable."""
        if image.nbytes > MAX_FRAME_BYTES:
            return
        if self.anchor is not None and self.anchor[1] != phase:
            self.anchor = None
        self.frames.append((image, {"frame": frame_id, "at": at, "phase": phase,
                                    "after_input": after_input, "shape": list(image.shape),
                                    "recognition_shape": list(recognition_shape), "observations": {}}))
        self.frame_bytes += image.nbytes
        while len(self.frames) > MAX_FRAMES or self.frame_bytes > MAX_FRAME_BYTES:
            anchor_is_oldest = self.anchor is not None and self.frames[0][1]["frame"] == self.anchor[0]
            if anchor_is_oldest and len(self.frames) > 2:
                self.frame_bytes -= self.frames[1][0].nbytes
                del self.frames[1]
            else:
                self.frame_bytes -= self.frames.popleft()[0].nbytes
                if anchor_is_oldest:
                    self.anchor = None

    def annotate(self, frame_id, key, fields, *, keep_for_phase=False):
        if self.frames and self.frames[-1][1]["frame"] == frame_id:
            _, row = self.frames[-1]
            row["observations"][key] = fields
            if keep_for_phase:
                self.anchor = (frame_id, row["phase"])

    def record_gate(self, frame_id, name, *, matched, interpretation, regions):
        if not self.frames or self.frames[-1][1]["frame"] != frame_id or not regions:
            return
        _, row = self.frames[-1]
        gates = row.setdefault("gates", {})
        if name in gates or len(gates) >= MAX_EXAMINED_REGIONS:
            return
        height, width = row["recognition_shape"][:2]
        native_height, native_width = row["shape"][:2]
        row["viewport"] = {"recognition_px": [0, 0, width, height], "native_px": [0, 0, native_width, native_height]}
        gates[name] = {"matched": matched, "interpretation": interpretation[:160],
                       "regions": tuple(dict.fromkeys(regions))[:MAX_EXAMINED_REGIONS]}
        if not matched:
            row.setdefault("first_unmet_gate", name)

    def record_input(self, frame_id, **fields):
        self.inputs.append({"frame": frame_id, **fields})

    def status(self):
        with self.lock:
            return {"directory": str(self.directory), "incomplete": self.incomplete,
                    "last_unretained": self.last_unretained, "latest": dict(self.latest)}

    def retain(self, slot, context, *, first_frame, last_frame):
        if slot not in SLOTS:
            with self.lock:
                self.incomplete += 1
                self.last_unretained = {"slot": slot, "frame": last_frame, "reason": context.get("reason"),
                                        "run_id": context.get("run_id"), "error": "unknown evidence slot"}
            return False
        frames = [(image, {**row, "observations": dict(row["observations"]), **(
            {"gates": dict(row["gates"])} if "gates" in row else {})}) for image, row in self.frames
                  if first_frame <= row["frame"] <= last_frame]
        if self.anchor is not None and first_frame <= self.anchor[0] <= last_frame:
            self.anchor = None
        not_buffered = last_frame - first_frame + 1 - len(frames)
        observed_count = len(frames)
        if slot == "dispatch-submitted":
            frames = frames[-1:]
        elif slot == "maintenance-submitted":
            offer = next((row["frame"] for _, row in reversed(frames) if "maintenance_offer" in row["observations"]), None)
            frames = [item for item in frames if item[1]["frame"] in (offer, last_frame)]
        elif slot in ("fort-survey", "fort-targets", "fort-move-preview", "fort-transfer"):
            key = {"fort-survey": "fort_focus", "fort-transfer": "fort_transfer_quote"}.get(slot, "fort_move_source")
            focus = next((row["frame"] for _, row in reversed(frames) if key in row["observations"]), None)
            frames = [item for item in frames if item[1]["frame"] in (focus, last_frame)]
        related = {row["after_input"] for _, row in frames} - {None}
        inputs = [row for row in self.inputs if row["input_id"] in related
                  or row["frame"] is not None and first_frame <= row["frame"] <= last_frame]
        case = {**context, "slot": slot, "first_frame": first_frame, "last_frame": last_frame, "inputs": inputs,
                "frames_not_buffered": not_buffered, "frames_sampled_out": observed_count - len(frames)}
        with self.lock:
            try:
                self.queue.put_nowait((case, frames))
            except Full:
                self.incomplete += 1
                self.last_unretained = {"slot": slot, "frame": last_frame, "reason": case["reason"],
                                        "run_id": case.get("run_id"), "error": "writer queue full"}
                return False
            self.latest[slot] = {"status": "queued", "frame": last_frame, "reason": case["reason"]}
        return True

    def write(self):
        while (job := self.queue.get()) is not None:
            case, frames = job
            slot = case["slot"]
            try:
                count, omitted = self.write_bundle(case, frames)
                result = {"status": "saved", "file": f"{slot}.zip", "frames": count, "omitted": omitted}
            except (OSError, TypeError, ValueError, cv2.error) as error:
                result = {"status": "failed", "error": str(error)}
            with self.lock:
                if result["status"] == "failed" or result.get("omitted"):
                    self.incomplete += 1
                # A newer request may already be queued for this slot.
                if self.latest[slot]["frame"] == case["last_frame"]:
                    self.latest[slot] = {**self.latest[slot], **result}

    def write_bundle(self, case, frames):
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = self.directory / f'{case["slot"]}.zip'
        staged = destination.with_suffix(".tmp")
        saved = []
        omitted = []
        payload_bytes = 0
        try:
            with ZipFile(staged, "w") as bundle:
                for image, row in reversed(frames):
                    ok, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                    if not ok:
                        raise ValueError("Native frame encoding failed")
                    if payload_bytes + encoded.nbytes > MAX_ARCHIVE_BYTES - MANIFEST_BYTES:
                        omitted.append(row["frame"])
                        continue
                    name = f'frame-{row["frame"]}.png'
                    content = encoded.tobytes()
                    bundle.writestr(name, content)
                    payload_bytes += len(content)
                    saved.append({**row, "file": name, "sha256": sha256(content).hexdigest()})
                if case["slot"].endswith("-refused"):
                    self.write_overlays(bundle, saved, {row["frame"]: image for image, row in frames}, payload_bytes)
                manifest = json.dumps({"version": 1, **case, "frames": list(reversed(saved)),
                                       "frames_over_byte_limit": omitted},
                                      ensure_ascii=False).encode("utf-8")
                if len(manifest) >= MANIFEST_BYTES // 2:
                    raise ValueError("Decision evidence metadata exceeded its byte allowance")
                bundle.writestr("manifest.json", manifest)
            staged.replace(destination)
        finally:
            staged.unlink(missing_ok=True)
        return len(saved), case["frames_not_buffered"] + len(omitted)

    @staticmethod
    def write_overlays(bundle, frames, images, payload_bytes):
        drawn = set()
        for row in frames:
            name = row.get("first_unmet_gate")
            if name is None:
                continue
            gate = row["gates"][name]
            signature = name, gate["interpretation"], gate["regions"], tuple(row["recognition_shape"])
            if signature in drawn:
                continue
            try:
                preview = mark_examined_regions(images[row["frame"]], row, gate)
                ok, encoded = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 82])
            except cv2.error:
                ok = False
            if not ok:
                row["annotation_omitted"] = "preview encoding failed"
                continue
            if payload_bytes + encoded.nbytes > MAX_ARCHIVE_BYTES - MANIFEST_BYTES:
                row["annotation_omitted"] = "archive byte limit"
                continue
            overlay_file = f'marked-{row["frame"]}.jpg'
            bundle.writestr(overlay_file, encoded.tobytes())
            row["annotated_file"] = overlay_file
            payload_bytes += encoded.nbytes
            drawn.add(signature)
            if len(drawn) == MAX_ANNOTATED_FRAMES:
                break

    def close(self):
        if not self.worker.is_alive():
            return
        try:
            self.queue.put(None, timeout=1)
        except Full:
            with self.lock:
                self.incomplete += 1
            return
        self.worker.join(timeout=5)
        if self.worker.is_alive():
            with self.lock:
                self.incomplete += 1
