# Changes in this update

- Added the optional black-and-gold Tk settings window, shared plan validation, inline diagnostics, headless process controls, and status reporting. `settings.bat` opens it. Console starts are unchanged.
- Added verified dispatch reconciliation, readiness metrics, roster controls, risk and reward gates, policy fixtures, and a repeatable benchmark. The live reader still waits for one battle report before releasing a march slot.
- Qualified the report identity and gem reader on a historical victory. Its 72-gem reward agreed with the observed balance change. Other icon-only reward fields stay unreadable unless identified by a verified label.
- Qualified read-only Apothecary occupancy and Barracks capacity and aggregate queue counters. `--inspect-maintenance` and the launcher can inspect those open panels. No job identifier or individual completion timer was verified. The command never taps.
- Added optional raw ADB capture and OCR downscaling. On the verification instance, raw 4K capture took 0.89–0.92 s versus 1.30–1.35 s for PNG across two captures each. The report's identity and gem amount matched at 4K and 1080p.
- Verified the launcher using real Tk widgets with the test window withdrawn. Deterministic tests use simulated game observations and a local stop signal. They do not enqueue, heal, train, dispatch, or use the host cursor.
- Added a paused expanded plan, a quick start, a detailed user guide, and known qualification gaps. Live training, automatic refill, treatment, and speedup execution remain unavailable.

## Reproduce the offline checks

Use the installed virtual environment. Run `python -m unittest` and `python benchmark_replay.py`. The benchmark reports median, p95, maximum, and the number of decision-ready dispatches above 50 ms. It does not include real capture, OCR, animation, or network wait.

Validation for this update: 45 tests passed. The 50-run fixture recorded 100 inputs, with a 0.46 ms median and 4.15 ms p95 decision-ready latency. No fixture input exceeded 50 ms.
