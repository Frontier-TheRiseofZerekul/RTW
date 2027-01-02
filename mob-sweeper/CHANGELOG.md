# Parallel sweep qualification and scheduler recovery

- Added independent outbound march confirmation using the exact commander, destination, and countdown. Verified two different outbound armies at the same time in a monitored game test.
- Advances mob search by its displayed index and result count. A changed scope, exhausted count, or repeated target ends the current search. Occupied targets are skipped.
- Short report reads preserve matched results and defer detailed casualty checks. Other eligible commanders can continue while a commander awaits a casualty review. Due reports and maintenance checks resume after a bounded wait.
- Added screen time budgets, recognized-screen recovery, and runtime reporting for stalled phases, due work, and measured input, capture, and OCR latency.
- Added optional return-march speedup controls in the existing launcher and JSON, with a shared reserve and session-limit controller. Live return speedups and unattended maintenance require qualified adapters.
- Monitored game checks also verified actual healing, owned treatment speedups, training, and refill.
- Reuses the verified order footer for the target level and exact defender power, including a sword-icon OCR variant observed in the live client. Due battle reports can interrupt the candidate search.
- Normalizes a verified Dáin Ironfoot OCR variant on march cards and battle reports. Rechecks tracked outbound movement without resubmitting a pending order.
- Deduplicates return speedup receipts by application ID even when the visible timer changes.
- Army-list scrolling waits for a changed, readable row instead of a fixed delay. An unreadable order has a short retry window. The live report includes capture and OCR counts per submitted order and completed sweeps per session minute.
- Compared live raw, PNG and gzip-compressed raw captures on the same map. Raw had the lowest median capture-to-decision time.
- Uses current-location search first and disables directional swipes by default. Opens the selected mob after its centered marker is visible, retries the same verified index once, and reads a new scope in place if opening a card changes the starting point. Due reports and maintenance can interrupt between search results.
- Keeps confirmed marches eligible for report reconciliation after a session cap stops new orders.
- Retries low-confidence casualty cells with normalized contrast while requiring two matching readings. Verified the fix against a live chart with zero wounded and one dead.
- Reuses recently read search coordinates to skip a destination reserved by a pending or active dispatch. Advances from the displayed index and bypasses already marching commanders in army selection.
- Skips visible routes that end at the centered search tile, and checks again on its mob card. Qualified against one observed route to a fort and six clear mob views. Different route colors and crossing lines are covered by local tests. In-game coverage of other players' route styles is still unverified.
- Leaves a matched quick battle report before extracting rewards from its captured frame. Casualty charts still require matching report details and may be reviewed separately.
- Moves on as soon as a shortcut shows a different march, skips countdowns longer than the pending march preview permits, and falls back to the matching battle report after a confirmation timeout.
- Treats mob search levels as upper bounds and validates each mob's actual level. A verified empty scope suppresses equal and smaller searches at that origin for the retry window.
- Checks reports when a verified march or an unresolved order is due. An unmatched check backs off for 15, 30, 60, then 90 seconds. Empty searches do not open old reports. The runner reviews deferred casualties when they are blocking the configured roster.
- Measures full report checks separately from the time between recognizing the report screen and issuing the exit input.
- Starts sweeping only after confirming the home search origin. A changed settlement starts with fresh search and travel observations while keeping dispatch receipts and session totals.
- Benchmarked experimental OCR against saved order and report frames. Order recognition went from 1.88 to 1.13 seconds median, and report recognition from 1.61 to 1.31 seconds median. The benchmarked readers remain optional.
- Passed 120 local tests and headless plan validation.

# Training drafts and labelled report inspection

- The training planner now rejects batches below an observed minimum without raising the order past its limits. The Conscript inspection read a 50-Militia, 40-second draft from both the queue preview and the slider. Four idle slots were verified after discarding it.
- Battle inspection now matches an open Commander or Fellowship EXP tooltip against the amount on its reward tile. The game showed no reports under the Mobs filter. Historical land-battle rewards validate the reader, and provide no comparable loss receipt for a sweep.
- The capped check ended with zero orders and zero spend. The [qualification results](REQUIREMENTS.md#capped-live-qualification-results) document the remaining gates.
- Passed 80 offline tests and headless launcher validation.

# Live preview and reward verification

- Fixed safe difficulty recognition when the client splits **Evenly matched** across two aligned OCR tokens. Fixed report identity when OCR attaches a level to the commander name.
- Distinguished Commander and Fellowship EXP using labelled live samples. The reader reported the same amounts at 1280, 1920 and 3840 pixels wide. Mathom coins and Ring EXP remain unverified.
- Conscript inspection now reports explicitly idle queue positions and an empty draft when the game displays it. The live qualification made no submissions or spends. See the [live observations and remaining gates](REQUIREMENTS.md#capped-live-qualification-results).
- Passed 77 offline tests and headless launcher validation.

# Roster refill and maintenance scheduling

- Connected named and verified automatic commander picks to the same refill planner with per-commander troop rules. Refill verification is cleared before dispatch so the returning army gets a fresh check.
- Persisted timers by training queue and treatment job. Fixtures verify training and healing while a march occupies the sweep slot, timer recovery after restart, and an immediate stop when the maintenance receipt or return to the map cannot be verified.
- Added partial read-only Apothecary draft row recognition for readable troop labels and their paired quantities. Live refill, training, treatment, owned speedups, and independent march identities still require qualification.
- Passed 72 offline tests and the normal headless launcher's plan validation. No live actions were submitted.

# Live capture and recognition profiling

- Added `benchmark_capture.py` for read-only map and battle-summary benchmarks. It reports transport, decode, resize, recognition, and total latency without printing battle details or saving frames. Runtime status now includes separate transport and decode timings.
- Added a lighter detector for strongly identified map and report screens. Full OCR still reads search results, army confirmation, targets, and battle amounts. Unclear scene reads fall back to full OCR. The cache reuses only pixel-identical crops across fresh captures and clears before input. The sampled live frames did not produce cross-frame cache hits.
- The level-decrement and Choose Army transitions now wait for the expected screen or changed level immediately after input. Readiness polling does not add a sleep once capture and recognition have already consumed the minimum poll interval.
- In 15 warm 4K raw captures per scene and setting, map recognition fell from 935 ms to 693 ms p50. Report recognition fell from 1,035 ms to 928 ms p50. Total capture-to-decision p50/p95 fell from 1.92/2.15 s to 1.82/1.93 s on the map, and from 2.21/2.29 s to 2.09/2.15 s on the sampled report. No new march or spending was tested.
- Raw CLI transport measured 904/923 ms p50/p95 in the separate six-sample format comparison. PNG measured 3,099/3,126 ms before host decoding. Guest-only raw and PNG captures discarded to `/dev/null` took 193 ms and 2,916 ms p50 including command overhead. Direct ADB was 22 ms faster at the raw median and 24 ms slower at p95. A persistent shell failed to deliver a consistent second raw frame, so the standard fresh capture path remains in use.
- Passed 67 offline tests. The local replay measured 5.31 ms p95 decision-ready-to-input across 100 simulated inputs. Zero exceeded 50 ms.

# Maintenance receipts and navigation

- Added a durable maintenance controller shared by the runner and fixture adapters. Refill, training, treatment and owned speedup tests cover exact preview checks, write-before-submit intents, lost responses, restart reconciliation, unchanged or mismatched receipts, and persistent session budgets. Live maintenance input adapters remain unavailable.
- Added a read-only Outfit reserve reader and launcher entry. Live inspection recognized a 73/73 command gauge and counted exact quantities on visible reserve cards. The whole stock remains unverified. Added capped next-test procedures for each unqualified action in [the requirements](REQUIREMENTS.md#smallest-next-live-qualification).
- Reused the initial successful ADB screenshot and replaced fixed report and Army opening delays with bounded checks for the expected screen. Report row verification also rejects the previous report's detail while a newly selected row loads. Three warm 4K test captures took 0.86–0.89 s raw versus 1.07–1.09 s with guest-side gzip. Warm map recognition took about 0.67–0.71 s per frame in the same test. The three observed return-navigation steps took 0.97–3.49 s each. These are live read-only navigation timings.
- Passed 62 offline tests. The local replay measured 5.69 ms p95 decision-ready latency with zero of 100 inputs above 50 ms. This replay excludes live capture, OCR, animations and game waits. No marches or maintenance actions were submitted.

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
