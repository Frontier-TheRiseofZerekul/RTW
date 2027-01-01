"""Repeat the sanitized one-sweep fixture and report local controller latency."""
import argparse
import contextlib
import io
import json
import time

import sweeper as s
from test_sweeper import SweepTests


def replay(runs):
    ready, gaps, whole = [], [], []
    for _ in range(runs):
        case = SweepTests("test_once_exits_after_one_verified_battle")
        start = time.perf_counter_ns()
        case.setUp()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                bot = case.replay_once()
            ready.extend(bot.ready_ms)
            gaps.extend(bot.input_gap_ms)
        finally:
            case.doCleanups()
        whole.append((time.perf_counter_ns() - start) / 1_000_000)
    return {"replays": runs, "decision_ready_to_input": s.Sweeper.sample_summary(ready),
            "between_test_inputs": s.Sweeper.sample_summary(gaps),
            "full_fixture_wall_time": s.Sweeper.sample_summary(whole),
            "scope": "Simulated game and OCR. No emulator, Android input or live march."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=50)
    args = parser.parse_args()
    if not 1 <= args.runs <= 1000:
        parser.error("--runs must be between 1 and 1000")
    print(json.dumps(replay(args.runs), indent=2))


if __name__ == "__main__":
    main()
