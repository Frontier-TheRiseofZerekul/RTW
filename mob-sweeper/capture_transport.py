"""One-shot screenshot measurement through an existing runner-owned device."""
import re
import subprocess
from time import perf_counter_ns

import cv2
import numpy as np

from emulator import Device


def check_capture_endpoint(serial, port):
    if not isinstance(serial, str) or not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", serial):
        raise ValueError("Capture comparison requires an explicit 127.0.0.1 ADB serial")
    if not 1 <= int(serial.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("The ADB serial port is out of range")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Capture comparison requires an explicit adb_server_port")


def decode_capture_jpeg(payload):
    """Require a complete JPEG from the screenshot command."""
    if not payload.startswith(b"\xff\xd8\xff") or not payload.endswith(b"\xff\xd9"):
        return None
    return cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)


def live_screenshot_routes(device, raw_decoder=Device.decode_raw):
    if not device.raw_supported:
        raise ValueError("The configured Android display did not supply supported raw RGBA")
    display_id = device.capture_id[0]
    if display_id is not None and not re.fullmatch(r"[0-9]{1,20}", str(display_id)):
        raise ValueError("Invalid screencap display ID")
    display = "" if display_id is None else f" -d {display_id}"
    return {
        "raw": (lambda timeout: device.sh(f"screencap{display}", timeout=timeout), raw_decoder),
        "jpeg": (lambda timeout: device.sh(f"screencap -j{display}", timeout=timeout), decode_capture_jpeg),
    }


def measure_screenshot_routes(routes, size, observe, samples, summarize, *, budget=None,
                              guard=None, progress=None, warmup=True, capture_pair_first=False):
    """Alternate one-shot codecs and compare exact decoded evidence."""
    stages = ("payload_ready_ms", "payload_bytes", "decode_ms", "recognition_ms", "whole_sample_ms")
    readings = {route: {stage: [] for stage in stages} for route in routes}
    reference = None
    deadline = None if budget is None else perf_counter_ns() + int(budget * 1_000_000_000)

    def verify(route, image, timing, record):
        nonlocal reference
        start, received, decoded, size_bytes = timing
        recognition_start = perf_counter_ns()
        observation = observe(image)
        decided = perf_counter_ns()
        if guard:
            guard()
        if deadline is not None and decided > deadline:
            raise ValueError("Capture comparison reached its time budget")
        if reference is None:
            reference = observation
        elif observation != reference:
            raise ValueError("Raw and JPEG evidence differed or the observed screen changed")
        if record:
            row = ((received - start) / 1_000_000, size_bytes, (decoded - received) / 1_000_000,
                   (decided - recognition_start) / 1_000_000, (decided - start) / 1_000_000)
            for stage, value in zip(stages, row):
                readings[route][stage].append(value)

    warmup_count = int(warmup)
    for sample in range(samples + warmup_count):
        order = tuple(routes) if sample % 2 == 0 else tuple(reversed(routes))
        pending = []
        record = sample >= warmup_count
        for route in order:
            if guard:
                guard()
            get_payload, decode = routes[route]
            start = perf_counter_ns()
            timeout = 5 if deadline is None else min(5, (deadline - start) / 1_000_000_000)
            if timeout <= 0:
                raise ValueError("Capture comparison reached its time budget")
            try:
                payload = get_payload(timeout)
            except subprocess.TimeoutExpired as error:
                raise ValueError(f"{route} capture exceeded the comparison timeout") from error
            received = perf_counter_ns()
            image = decode(payload)
            decoded = perf_counter_ns()
            valid = image is not None and image.shape[:2] == (size[1], size[0])
            if progress:
                progress(route, valid, start, received)
            if not valid:
                if route == "jpeg":
                    raise ValueError("screencap -j did not produce a complete JPEG at the raw capture resolution")
                raise ValueError("Raw capture did not produce a complete frame at the expected resolution")
            if guard:
                guard()
            captured = (route, image, (start, received, decoded, len(payload)))
            if capture_pair_first:
                pending.append(captured)
            else:
                verify(*captured, record=record)
        for captured in pending:
            verify(*captured, record=record)

    formats = {}
    for route, measurements in readings.items():
        sizes = sorted(measurements.pop("payload_bytes"))
        formats[route] = {
            "payload_bytes": {"min": sizes[0], "p50": sizes[(len(sizes) - 1) // 2], "max": sizes[-1]},
            **{stage: summarize(values) for stage, values in measurements.items()},
        }
    return formats
