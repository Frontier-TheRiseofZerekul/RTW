"""Read-only comparison between a pinned Windows window and authoritative guest screenshots."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import subprocess
from time import perf_counter_ns

import cv2
import numpy as np


MAX_SAMPLES = 20
MAX_AGE_100NS = 2_500_000


def canonical_runner_files(runner_root, script_directory):
    """Bind the optional probe to the explicitly pinned primary checkout."""
    runner = Path(runner_root)
    if not runner.is_absolute():
        raise ValueError("--window-runner-root must be RTW1's absolute runner directory")
    runner = runner.resolve(strict=True)
    if runner != Path(script_directory).resolve(strict=True):
        raise ValueError("Run the window checkpoint from inside the pinned RTW1 runner checkout")
    metadata = runner.parent / ".git"
    if not metadata.is_dir() or metadata.resolve() != metadata or not (metadata / "HEAD").is_file():
        raise ValueError("The window checkpoint requires RTW1's primary Git checkout")
    lock, config = runner / "runner.lock", runner / "config.json"
    for path in (lock, config):
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"The canonical RTW1 directory must contain its own existing {path.name}")
    return lock, config


def runner_config_signature(path):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The canonical config.json must be a local regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class WindowViewport:
    hwnd: int
    pid: int
    process_image: str
    window_width: int
    window_height: int
    x: int
    y: int
    width: int
    height: int

    def __post_init__(self):
        if not 0 < self.hwnd < 2**64 or not 0 < self.pid < 2**32:
            raise ValueError("A positive pinned HWND and PID are required")
        image = Path(self.process_image)
        if not image.is_absolute() or image.suffix.lower() != ".exe":
            raise ValueError("The pinned process image must be an absolute executable path")
        if (not 0 < self.window_width <= 8192 or not 0 < self.window_height <= 8192
                or not 0 < self.width <= 3840 or not 0 < self.height <= 2160 or self.x < 0 or self.y < 0
                or self.x + self.width > self.window_width or self.y + self.height > self.window_height):
            raise ValueError("The viewport must fit within the pinned window dimensions")

    @classmethod
    def from_args(cls, window):
        hwnd, pid, image, *geometry = window
        return cls(int(hwnd, 0), int(pid), image, *(int(part) for part in geometry))

    def command(self, helper, start_100ns, samples):
        return [str(helper), str(self.hwnd), str(self.pid), self.process_image,
                *map(str, (self.window_width, self.window_height, self.x, self.y, self.width, self.height,
                           start_100ns, samples))]


def decode_window_capture(payload, pin, start_100ns, end_100ns, sample_limit):
    """Validate native timing evidence and extract the two in-memory BGRA viewports."""
    separator = payload.find(b"\n", 0, 8193)
    if separator < 0:
        raise ValueError("Window capture returned a missing or oversized metadata header")
    info = json.loads(payload[:separator])
    pixels = memoryview(payload)[separator + 1:]
    frame_bytes = pin.width * pin.height * 4
    if (not isinstance(info, dict) or type(info.get("protocol")) is not int or info["protocol"] != 1
            or info.get("frame_bytes") != frame_bytes
            or len(pixels) != 2 * frame_bytes):
        raise ValueError("Window capture bytes do not match the pinned BGRA viewport")
    stale = info.get("stale_rejections")
    if (type(info.get("initial_background")) is not bool or type(info.get("final_background")) is not bool
            or type(stale) is not int or stale < 0):
        raise ValueError("Window capture returned invalid visibility metadata")
    samples = info.get("samples")
    if not isinstance(samples, list) or not 2 <= len(samples) <= sample_limit:
        raise ValueError("Window capture returned an invalid fresh-frame sample count")
    previous_render = previous_ready = start_100ns
    for sample in samples:
        if (not isinstance(sample, list) or len(sample) != 6
                or any(type(value) is not int for value in sample[:4])
                or any(type(value) is not bool for value in sample[4:])):
            raise ValueError("Window capture returned an invalid timestamp or visibility flag")
        rendered, acquired, copied, verified, _, _ = sample
        if not (previous_render < rendered <= acquired <= copied <= verified <= end_100ns
                and previous_ready <= acquired and verified - rendered <= MAX_AGE_100NS):
            raise ValueError("Window capture returned a stale or out-of-order compositor frame")
        previous_render, previous_ready = rendered, verified

    def image(offset):
        rgba = np.frombuffer(pixels, dtype=np.uint8, count=frame_bytes, offset=offset)
        return cv2.cvtColor(rgba.reshape(pin.height, pin.width, 4), cv2.COLOR_BGRA2BGR)

    return info, image(0), image(frame_bytes)


def upstream_raw_matches(window, raw):
    """Require both color and structure parity after a proportional viewport transform."""
    window_color = cv2.resize(window, (160, 90), interpolation=cv2.INTER_AREA)
    raw_color = cv2.resize(raw, (160, 90), interpolation=cv2.INTER_AREA)
    channel_delta = cv2.absdiff(window_color, raw_color)
    intensity_delta = cv2.absdiff(cv2.cvtColor(window_color, cv2.COLOR_BGR2GRAY),
                                  cv2.cvtColor(raw_color, cv2.COLOR_BGR2GRAY))
    color_mean = float(channel_delta.mean())
    changed_share = float((intensity_delta > 16).mean())
    return color_mean <= 6.0 and changed_share <= .08, {
        "mean_color_difference": round(color_mean, 3),
        "changed_structure_share": round(changed_share, 4),
    }


def qualify_window_capture(device, pin, helper, observe, summarize, *, samples=MAX_SAMPLES,
                           raw_capture=None, verify_runner=None, run=subprocess.run, now=perf_counter_ns):
    """Observe and compare the native source. The existing device remains the runtime source."""
    if not 2 <= samples <= MAX_SAMPLES:
        raise ValueError("Window capture sample budget must be between 2 and 20")
    identity = device.serial, device.capture_id, device.w, device.h, device.input_generation
    if identity[-1] != 0 or not device.raw_supported:
        raise ValueError("Window capture requires the configured raw device and zero inputs")
    # A host surface rounds scaled edges to whole pixels, e.g. 1778 x 1000 at 16:9.
    difference = abs(pin.width * device.h - pin.height * device.w)
    if 2 * difference > max(device.w, device.h):
        raise ValueError("The pinned viewport must preserve the Android capture aspect ratio")

    def guard():
        if verify_runner is not None:
            verify_runner()
        current = device.serial, device.capture_id, device.w, device.h, device.input_generation
        if current != identity or not device.raw_supported:
            raise ValueError("The raw display, capture mode, or input generation changed")

    recognition_times = []

    def verify_frame(frame):
        start = now()
        if (not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3
                or float(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA).std()) < 5):
            raise ValueError("The capture produced a black or unusable game viewport")
        observation = observe(frame)
        recognition_times.append((now() - start) / 1_000_000)
        return observation

    take_raw = raw_capture or device.shot
    guard()

    def snapshot():
        raw = take_raw()
        if not isinstance(raw, np.ndarray) or raw.shape[:2] != (identity[3], identity[2]):
            raise ValueError("The raw screenshot does not match the pinned Android size")
        return raw

    raw_before = snapshot()
    guard()
    reference = verify_frame(raw_before)
    guard()
    started = now() // 100
    try:
        result = run(pin.command(helper, started, samples), capture_output=True, timeout=12,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise ValueError("The bounded native window capture timed out") from error
    stopped = now() // 100
    guard()
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise ValueError(f"Native window capture blocked: {reason or 'no usable window frames'}")
    info, first, last = decode_window_capture(result.stdout, pin, started, stopped, samples)
    raw_after = snapshot()
    guard()
    if verify_frame(raw_after) != reference or verify_frame(first) != reference or verify_frame(last) != reference:
        raise ValueError("Game screen or exact displayed scope differed between the raw and window frames")
    guard()
    before_ok, before_values = upstream_raw_matches(first, raw_before)
    after_ok, after_values = upstream_raw_matches(last, raw_after)
    if not (before_ok and after_ok):
        raise ValueError("Window viewport pixels did not match the authoritative raw game area")

    events = info["samples"]
    all_background = info["initial_background"] and info["final_background"] and all(event[4] for event in events)
    possible_occlusion = sum(event[5] for event in events)
    first_stamp = cv2.resize(first, (160, 90), interpolation=cv2.INTER_AREA)
    last_stamp = cv2.resize(last, (160, 90), interpolation=cv2.INTER_AREA)
    pixels_changed = float((cv2.absdiff(first_stamp, last_stamp).max(axis=2) > 6).mean()) > .002
    if all_background and pixels_changed:
        background = "fresh_compositor_frames_and_viewport_changed"
    elif all_background:
        background = "compositor_frames_fresh_viewport_change_unverified"
    else:
        background = "continuous_background_unverified"
    guard()
    return {
        "screen": reference[0], "sample_count": len(events), "exact_scope_parity": True,
        "input_generation": identity[-1], "runtime_capture": "raw", "background": background,
        "background_frame_count": sum(event[4] for event in events),
        "possibly_occluded_frame_count": possible_occlusion, "minimized": False,
        "viewport_pixels_changed": pixels_changed, "stale_frames_rejected": info["stale_rejections"],
        "viewport_similarity": {"first": before_values, "last": after_values},
        "first_frame_ready_ms": round((events[0][3] - started) / 10_000, 3),
        "timing_source": "Windows compositor and host QPC",
        "frame_timestamps_ms": [{"render": (rendered - started) / 10_000,
                                 "acquired": (acquired - started) / 10_000,
                                 "copied": (copied - started) / 10_000,
                                 "verified": (verified - started) / 10_000,
                                 "background": away, "possible_occlusion": overlap}
                                for rendered, acquired, copied, verified, away, overlap in events],
        "scope_recognition_ms": summarize(recognition_times),
        "compositor_to_ready_ms": summarize([(event[3] - event[0]) / 10_000 for event in events]),
        "gpu_to_cpu_ms": summarize([(event[2] - event[1]) / 10_000 for event in events]),
        "frame_interval_ms": summarize([(right[0] - left[0]) / 10_000
                                        for left, right in zip(events, events[1:])]),
    }
