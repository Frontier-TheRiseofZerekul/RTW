"""Measure the live read-only capture and recognition path on an already open game panel."""
import argparse
import json
from time import perf_counter_ns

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--screen", choices=("map", "reports"), default="map")
    parser.add_argument("--format", choices=("raw", "png"), dest="capture_format")
    parser.add_argument("--ocr-threads", type=int, help="Limit CPU inference threads for this measurement only")
    parser.add_argument("--full-scene-ocr", action="store_true", help="Compare with full detection on every region")
    args = parser.parse_args()
    if not 5 <= args.samples <= 40:
        parser.error("--samples must be between 5 and 40")
    if args.ocr_threads is not None and not 1 <= args.ocr_threads <= 16:
        parser.error("--ocr-threads must be between 1 and 16")
    try:
        config = load_config()
        if args.capture_format:
            config["capture_mode"] = args.capture_format
        result = benchmark(config, args.samples, args.screen, args.ocr_threads, not args.full_scene_ocr)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"Capture benchmark stopped: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
