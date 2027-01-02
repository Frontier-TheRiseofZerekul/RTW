"""Measure read-only capture and recognition on a live panel or saved order fixture."""
import argparse
import json
import re
import socket
import struct
from time import perf_counter_ns

import cv2

from sweeper import Device, Reader, Sweeper, load_config, recognition_frame


def recognize(reader, frame, screen):
    if reader.screen(frame) != screen:
        raise ValueError(f"Expected an open {screen} screen")
    if screen == "reports":
        detail = reader.battle_detail(frame)
        if detail is None:
            raise ValueError("Open a completed battle report with its summary visible")
        return detail, reader.battle_evidence(frame)
    return screen, reader.panel(frame)


def benchmark(config, samples, screen, threads=None, fast_scene=True):
    device = Device(config)
    reader = Reader(inference_threads=threads, fast_scene=fast_scene)
    readings = {stage: [] for stage in ("capture_transport", "decode", "resize", "recognition", "capture_to_decision")}
    expected = None
    warmup_ms = None
    warmup_calls = reader.ocr_calls
    warmup_hits = reader.ocr_cache_hits
    for number in range(samples + 1):
        begin = perf_counter_ns()
        image = device.shot()
        captured = perf_counter_ns()
        frame = recognition_frame(image, config.get("ocr_width"))
        normalized = perf_counter_ns()
        observation = recognize(reader, frame, screen)
        decided = perf_counter_ns()
        if number == 0:
            expected = observation
            warmup_ms = (decided - begin) / 1_000_000
            warmup_calls, warmup_hits = reader.ocr_calls, reader.ocr_cache_hits
            continue
        if observation != expected:
            raise ValueError("Game observations changed during the benchmark. Reopen one stable panel and retry")
        readings["capture_transport"].append(device.capture_transport_ms)
        readings["decode"].append(device.capture_decode_ms)
        readings["resize"].append((normalized - captured) / 1_000_000)
        readings["recognition"].append((decided - normalized) / 1_000_000)
        readings["capture_to_decision"].append((decided - begin) / 1_000_000)
    return {"screen": screen, "samples": samples, "capture_format": "raw" if device.raw_supported else "png",
            "ocr_threads": reader.inference_threads, "fast_scene_ocr": fast_scene,
            "first_observation_ms": round(warmup_ms, 3),
            "ocr_calls": reader.ocr_calls - warmup_calls, "exact_crop_cache_hits": reader.ocr_cache_hits - warmup_hits,
            "timings": {stage: {key: value for key, value in Sweeper.sample_summary(values).items()
                                if key != "over_50_ms"} for stage, values in readings.items()}}


def receive_exact(stream, destination):
    remaining = memoryview(destination)
    while remaining:
        count = stream.recv_into(remaining)
        if count == 0:
            raise ValueError("ADB closed the raw capture before the expected byte count")
        remaining = remaining[count:]


def check_capture_endpoint(serial, port):
    if not isinstance(serial, str) or not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", serial):
        raise ValueError("Raw transport comparison requires an explicit 127.0.0.1 ADB serial")
    if not 1 <= int(serial.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("The ADB serial port is out of range")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Raw transport comparison requires an explicit adb_server_port")


def raw_loopback_capture(serial, port, width, height, display_id):
    """Receive raw screencap through the existing ADB server without launching a client."""
    check_capture_endpoint(serial, port)
    if not 0 < width <= 8192 or not 0 < height <= 8192:
        raise ValueError("Expected capture dimensions are out of range")
    if display_id is not None and not re.fullmatch(r"[0-9]{1,20}", str(display_id)):
        raise ValueError("Invalid screencap display ID")
    display = "" if display_id is None else f" -d {display_id}"
    requests = (f"host:transport:{serial}", f"exec:screencap{display}")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as stream:
        status = bytearray(4)
        for request in requests:
            message = request.encode("ascii")
            stream.sendall(f"{len(message):04x}".encode("ascii") + message)
            receive_exact(stream, status)
            if status != b"OKAY":
                raise ValueError("ADB rejected the explicit device or raw screenshot request")
        header = bytearray(16)
        receive_exact(stream, header)
        observed_width, observed_height, pixel_format, _ = struct.unpack("<IIII", header)
        if (observed_width, observed_height, pixel_format) != (width, height, 1):
            raise ValueError("ADB returned a different frame size or pixel format")
        frame = bytearray(16 + width * height * 4)
        frame[:16] = header
        receive_exact(stream, memoryview(frame)[16:])
        if stream.recv(1):
            raise ValueError("ADB sent unexpected trailing bytes after the raw frame")
    return frame


def compare_raw_transport(config, samples, screen, threads=None, fast_scene=True):
    serial, port = config.get("adb_serial"), config.get("adb_server_port")
    check_capture_endpoint(serial, port)
    device = Device({**config, "capture_mode": "raw"})
    if not device.raw_supported:
        raise ValueError("The configured Android display did not supply supported raw RGBA")
    width, height, display_id = device.w, device.h, device.capture_id[0]
    display = "" if display_id is None else f" -d {display_id}"
    captures = {"cli": lambda: device.sh(f"screencap{display}", timeout=5),
                "loopback": lambda: raw_loopback_capture(serial, port, width, height, display_id)}
    readers = {route: Reader(inference_threads=threads, fast_scene=fast_scene) for route in captures}
    timings = {route: {name: [] for name in ("transport", "decode", "capture_to_decision")} for route in captures}
    expected = None
    for sample in range(samples + 1):
        routes = tuple(captures) if sample % 2 == 0 else tuple(reversed(captures))
        for route in routes:
            reader = readers[route]
            reader.invalidate()
            start = perf_counter_ns()
            raw = captures[route]()
            received = perf_counter_ns()
            image = Device.decode_raw(raw)
            decoded = perf_counter_ns()
            if image is None or image.shape[:2] != (height, width):
                raise ValueError(f"{route} did not return the expected raw image")
            frame = recognition_frame(image, config.get("ocr_width"))
            observation = recognize(reader, frame, screen)
            decided = perf_counter_ns()
            if expected is None:
                expected = observation
            elif observation != expected:
                raise ValueError("Capture routes disagreed on screen evidence or the screen changed")
            if sample:
                timings[route]["transport"].append((received - start) / 1_000_000)
                timings[route]["decode"].append((decoded - received) / 1_000_000)
                timings[route]["capture_to_decision"].append((decided - start) / 1_000_000)
    return {"screen": screen, "samples": samples, "bytes_per_frame": 16 + width * height * 4,
            "recognition_parity": True, "routes": {
                route: {stage: Sweeper.sample_summary(values) for stage, values in readings.items()}
                for route, readings in timings.items()}}


def order_observation(reader, frame):
    if not reader.army_screen(frame):
        raise ValueError("Expected Choose Army with the selected sweep order visible")
    target = reader.sweep_target(frame)
    selected = [row for row in reader.armies(frame) if Sweeper.highlighted(frame, row["y"])]
    can_send, seconds, cost = reader.order(frame)
    power, difficulty = reader.target_power(frame), reader.encounter_difficulty(frame)
    if (target is None or len(selected) != 1 or not can_send
            or any(value is None for value in (seconds, cost, power, difficulty,
                                               selected[0]["stamina"], selected[0]["power"]))):
        raise ValueError("The selected sweep preview did not yield the complete dispatch evidence")
    row = selected[0]
    return (target, row["name"], row["level"], row["stamina"], row["power"], seconds, cost, power, difficulty)


def compare_recognition(config, samples, mode, threads=None, image_path=None, fast_scene=True):
    """A/B on the same captured frame. Fixture mode does not instantiate Device."""
    device = None
    fixture = None
    if image_path:
        fixture = cv2.imread(image_path)
        if fixture is None:
            raise ValueError("Could not read the supplied frame fixture")
    else:
        device = Device(config)
    if mode == "report":
        def observe(reader, frame):
            return recognize(reader, frame, "reports")
        option, parity_key = "fast_report_ocr", "report_evidence_parity"
    else:
        observe = order_observation
        option, parity_key = "shared_order_ocr", "complete_order_parity"
    readers = {label: Reader(inference_threads=threads, fast_scene=fast_scene, **{option: shared})
               for label, shared in (("separate", False), ("shared", True))}
    times = {label: [] for label in readers}
    calls = {label: [] for label in readers}
    capture = []
    for sample in range(samples + 1):
        start = perf_counter_ns()
        image = device.shot() if device else fixture
        if sample and device:
            capture.append((perf_counter_ns() - start) / 1_000_000)
        frame = recognition_frame(image, config.get("ocr_width"))
        observations = {}
        modes = tuple(readers) if sample % 2 == 0 else tuple(reversed(readers))
        for label in modes:
            reader = readers[label]
            reader.invalidate()
            before = reader.ocr_calls
            start = perf_counter_ns()
            observations[label] = observe(reader, frame)
            if sample:
                times[label].append((perf_counter_ns() - start) / 1_000_000)
                calls[label].append(reader.ocr_calls - before)
        if observations["separate"] != observations["shared"]:
            raise ValueError(f"Separate and shared readers returned different {mode} evidence")
    return {"samples": samples, "source": "fixture" if fixture is not None else "live",
            parity_key: True, "fast_scene_ocr": fast_scene, "capture": Sweeper.sample_summary(capture) if capture else None,
            "readers": {label: {"recognition": Sweeper.sample_summary(times[label]), "ocr_calls": calls[label]}
                        for label in readers}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--screen", choices=("map", "reports"), default="map")
    parser.add_argument("--format", choices=("raw", "png"), dest="capture_format")
    parser.add_argument("--ocr-threads", type=int, help="Limit CPU inference threads for this measurement only")
    parser.add_argument("--full-scene-ocr", action="store_true", help="Compare with full detection on every region")
    comparisons = parser.add_mutually_exclusive_group()
    comparisons.add_argument("--compare-order-ocr", action="store_true", help="Compare complete evidence on one selected sweep order")
    comparisons.add_argument("--compare-report-ocr", action="store_true", help="Compare identity and evidence on a battle report")
    comparisons.add_argument("--compare-raw-transport", action="store_true",
                             help="Compare raw ADB CLI capture with the existing loopback server")
    parser.add_argument("--image", help="Use a saved frame for OCR comparison without connecting to ADB")
    args = parser.parse_args()
    if not 5 <= args.samples <= 40:
        parser.error("--samples must be between 5 and 40")
    if args.ocr_threads is not None and not 1 <= args.ocr_threads <= 16:
        parser.error("--ocr-threads must be between 1 and 16")
    if args.image and not (args.compare_order_ocr or args.compare_report_ocr):
        parser.error("--image requires an OCR comparison")
    if args.compare_report_ocr and args.full_scene_ocr:
        parser.error("--compare-report-ocr requires fast scene OCR to test the alternative reader")
    if args.compare_raw_transport and args.capture_format == "png":
        parser.error("--compare-raw-transport requires raw capture")
    try:
        config = load_config() if not args.image else {}
        if args.capture_format:
            config["capture_mode"] = args.capture_format
        if args.compare_order_ocr or args.compare_report_ocr:
            mode = "report" if args.compare_report_ocr else "order"
            result = compare_recognition(config, args.samples, mode, args.ocr_threads, args.image, not args.full_scene_ocr)
        elif args.compare_raw_transport:
            result = compare_raw_transport(config, args.samples, args.screen, args.ocr_threads, not args.full_scene_ocr)
        else:
            result = benchmark(config, args.samples, args.screen, args.ocr_threads, not args.full_scene_ocr)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Capture benchmark stopped: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
