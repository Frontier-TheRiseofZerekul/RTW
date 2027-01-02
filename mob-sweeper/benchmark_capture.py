"""Measure read-only capture and recognition on a live panel or saved order fixture."""
import argparse
import json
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


def compare_order_ocr(config, samples, threads=None, image_path=None, fast_scene=True):
    """A/B on the same captured frame. Fixture mode does not instantiate Device."""
    device = None
    fixture = None
    if image_path:
        fixture = cv2.imread(image_path)
        if fixture is None:
            raise ValueError("Could not read the supplied order fixture")
    else:
        device = Device(config)
    readers = {label: Reader(inference_threads=threads, fast_scene=fast_scene, shared_order_ocr=shared)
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
            observations[label] = order_observation(reader, frame)
            if sample:
                times[label].append((perf_counter_ns() - start) / 1_000_000)
                calls[label].append(reader.ocr_calls - before)
        if observations["separate"] != observations["shared"]:
            raise ValueError("Separate and shared readers returned different dispatch evidence")
    return {"samples": samples, "source": "fixture" if fixture is not None else "live",
            "complete_order_parity": True, "fast_scene_ocr": fast_scene, "capture": Sweeper.sample_summary(capture) if capture else None,
            "readers": {label: {"recognition": Sweeper.sample_summary(times[label]), "ocr_calls": calls[label]}
                        for label in readers}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--screen", choices=("map", "reports"), default="map")
    parser.add_argument("--format", choices=("raw", "png"), dest="capture_format")
    parser.add_argument("--ocr-threads", type=int, help="Limit CPU inference threads for this measurement only")
    parser.add_argument("--full-scene-ocr", action="store_true", help="Compare with full detection on every region")
    parser.add_argument("--compare-order-ocr", action="store_true", help="Compare complete evidence on one selected sweep order")
    parser.add_argument("--image", help="Use a saved image for order OCR comparison without connecting to ADB")
    args = parser.parse_args()
    if not 5 <= args.samples <= 40:
        parser.error("--samples must be between 5 and 40")
    if args.ocr_threads is not None and not 1 <= args.ocr_threads <= 16:
        parser.error("--ocr-threads must be between 1 and 16")
    if args.image and not args.compare_order_ocr:
        parser.error("--image requires --compare-order-ocr")
    try:
        config = load_config() if not args.image else {}
        if args.capture_format:
            config["capture_mode"] = args.capture_format
        if args.compare_order_ocr:
            result = compare_order_ocr(config, args.samples, args.ocr_threads, args.image, not args.full_scene_ocr)
        else:
            result = benchmark(config, args.samples, args.screen, args.ocr_threads, not args.full_scene_ocr)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Capture benchmark stopped: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
