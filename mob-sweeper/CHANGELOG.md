# Battle and treatment inspection

- Added read-only battle inspection to the Activity tab and `start.bat --inspect-battle`. The sampled historical victory showed 72 gems, 10,950 stone, 10,950 grain, 43 wounded, and 67 dead. The runner associates chart losses with a matching report and records wounded and dead separately in the session and commander totals. Unverified reward and casualty fields stay unknown.
- Added read-only Apothecary draft inspection. An unsubmitted selection of 423 Heralds displayed 4,230 grain and a duration of 17m 37s. The preview alone cannot verify exact stock, safe treatment, or speedup use. The Barracks showed 0/4 Conscript and 0/1 Hire queues. Individual job timers and independent march identities remain unqualified live.
- Passed 50 offline tests. The 50-run replay recorded 100 inputs at 0.454 ms median and 5.595 ms p95 decision-ready latency, with zero over 50 ms. The replay excludes real capture, OCR and game waits. The live checks used historical reports and inspection panels. They issued no sweep, treatment, training, refill, or speedup action.

# Launcher, control and replay validation

- Added the optional black-and-gold Tk settings window, shared plan validation, inline diagnostics, headless process controls, and status reporting. `settings.bat` opens it. Console starts are unchanged.
- Added verified dispatch reconciliation, readiness metrics, roster controls, risk and reward gates, policy fixtures, and a repeatable benchmark. The live reader still waits for one battle report before releasing a march slot.
- Qualified the report identity and gem reader on a historical victory. Its 72-gem reward agreed with the observed balance change.
- Qualified read-only Apothecary occupancy and Barracks capacity and aggregate queue counters. `--inspect-maintenance` and the launcher can inspect those open panels. No job identifier or individual completion timer was verified. The command never taps.
- Added optional raw ADB capture and OCR downscaling. On the verification instance, raw 4K capture took 0.89–0.92 s versus 1.30–1.35 s for PNG across two captures each. The report's identity and gem amount matched at 4K and 1080p.
- Verified the launcher using real Tk widgets with the test window withdrawn. Deterministic tests use simulated game observations and a local stop signal. They do not enqueue, heal, train, dispatch, or use the host cursor.
- Added a paused expanded plan, a quick start, a detailed user guide, and known qualification gaps. Live training, automatic refill, treatment, and speedup execution remain unavailable.

## Reproduce the offline checks

Use the installed virtual environment. Run `python -m unittest` and `python benchmark_replay.py`. The benchmark reports median, p95, maximum, and the number of decision-ready dispatches above 50 ms. It does not include real capture, OCR, animation, or network wait.

Validation for this update: 45 tests passed. The 50-run fixture recorded 100 inputs, with a 0.46 ms median and 4.15 ms p95 decision-ready latency. No fixture input exceeded 50 ms.
