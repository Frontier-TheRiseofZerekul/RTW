# Rise to Automate (RTA) — roadmap

**Updated 2027-01-02.** RTA is an optional headless and GUI-driven Android game automation tool. This is the canonical delivery roadmap; [detailed requirements](mob-sweeper/REQUIREMENTS.md), [bug register](BUGS-TO-FIX.md), and [usage](mob-sweeper/README.md) supplement it. The canonical branch is `RTA`; historical 2022 game data lives on `legacy-1.0-data`.

## Current release gate — fix existing functionality before adding more features

**Live runner paused at user direction; fix known defects before starting the next integrated trial.** No arbitrary commander ceiling. The user may specify a total/concurrent cap or select Unlimited, meaning all genuinely available eligible slots the game permits. The latest integrated, tested revision and exact effective plan must be reported by the runner; a stale checkout or mixed executable must not silently launch.

Sweeping has first claim on a ready commander and a verified current battle completion. Give maintenance available idle time or use it to prepare an otherwise unavailable army. A refused or unresolved maintenance task keeps its own reservation and reason while independent sweep work continues from a verified game screen.

| Priority | Capability | Release acceptance |
|---|---|---|
| P0 | Shared screen/state engine | A recognized current state authorizes each action; fresh frame after action and verified next state; no blind redundant clicks, repeated search loops, stale footer/quote, or unbounded retries. Preserve a durable intent and refuse uncertain duplicate actions. |
| P0 | Sustained sweep scheduler | Discover actual full eligible roster, configurable include/exclude and automatic/hybrid selection; no hard-coded ceiling. Demonstrate at least five simultaneous unique outbound marches if game and roster support it, otherwise give per-commander evidence of the real limit. Continue through completions and fresh readiness, fill freed slots without unnecessary idle or repeated target scans. |
| P0 | Army preparation and replenishment | Actual named troop dropdown, verified weighted command cost and actual selected commander capacity; exact quantities, auto, headcount/command ratios, optional per-commander overrides. Fill empty or underfilled commanders using selected units and reserves, verify named before/after army and reserve changes, never silently substitute. Do not use one absolute troop count across different capacities. |
| P0 | Current sweep report | On fresh verified completion only, immediately capture the one matching report. Never open reports on unrelated idle badges or scan historical reports. Persist exact win/loss, rewards, casualty fields and unknowns; unknown is not zero. Handle restart without false active reservations or duplicate orders. |
| P1 | Apothecary | Default Select All, configured restrictions optional; verify actual eligible wounds, exact resource quote, active treatment/queue and finished treatment. Optional owned speedups with cap/reserve and observed timer/inventory changes. |
| P1 | Barracks | Detect idle and active queues and their remaining times; select configured troop, validate named quantity and resource budget, verify new queue and actual stock gain on completion. Do not poll busy queues unnecessarily. |
| P1 | Gold levy | Verify availability/reset and gold balance, perform configured free levy; optional gem doubling only when explicitly enabled and cost/cap verified. Record resulting gold and any spent gems. |
| P1 | Recall acceleration | Optional per-plan recall speedup using current returning commander, verified item/cost/reserve and before/after timer/inventory. Never speed up outbound or unrelated marches. |
| P1 | Speed and responsiveness | Distinguish input-ready time, capture, OCR, transport and real game waiting. Target <=50 ms controllable decision-to-input; diagnose all avoidable gaps >1.5 seconds, and target shortest verified end-to-end actions. Use actual frames, bounded latest-frame capture and shared scoped recognition. |
| P1 | Practical launcher | Black-and-gold usable GUI and headless JSON share one validated plan; explicit Unlimited, named commander/troop controls, ratios, weights, availability/reserves, game difficulty and exact mob levels, clear live status and safe stop. Never invent missing UI values. |
| P1 | Verified output | Session report: actual sweeps, wins/losses/draws, per-commander XP and loss counts, total resource/XP/Mathom coins/gems, replenishment/healing/training/levy/speedups; distinguish unverified rewards and separate spend. |
| P2 | Source-backed game catalog | Update comprehensive datasheet with original 2022 sources and current verified game dataset kept separately by source/version; use exact currently verified roster/command costs in UI, stale or unknown marked. |
| P2 | Engineering reuse | Adapt useful MIT-licensed FGA capture, scene matching, bounded timing, and cancellation primitives (pinned source commit 653df9378302273c1d4eaffc65ac4d8a1001e97c); include license/attribution where required; validate measured gains on RTA replay and live flow. |

## Evidence and release process (DM Heaven discipline)

1. Reproduce real defects from preserved local observations. Record root cause in [BUGS-TO-FIX.md](BUGS-TO-FIX.md); distinguish source-confirmed, deterministic fixture, measured replay, actual live behavior, and unresolved.
2. Fix shared invariant/primitive rather than screen-specific sleeps. Add a regression that fails on the old behavior, including full state sequences and multiple commander flows. Verify preservation, refusal and recovery, not just success.
3. Integrate the latest tested commit from all lanes; seal revision/plan for the actual launch, publish only verified changes on `RTA`, verify remote commit. Do not hot-reload stale code during an in-flight action.
4. Independent review of material behavioral changes and one bounded monitored live integrated test. Observe both script trace and actual game screen. Only the integrated script sends inputs, no manual AI game actions. Stop at a repeated defect, preserve evidence, fix and retest; no unproductive polling or needless duplicate qualification.
5. A release is not complete because a unit test passed. Require sustained multi-commander progress, actual maintenance outcomes and truthful session summaries. If fewer than five eligible commanders exist, prove why; never use an artificial test limit as proof. Do not bypass game constraints or spend beyond configured limits.

## Latest actual evidence (not release-complete)

- One prior real sweep, four distinct dispatches in a later limit trial, peak two simultaneous observed; the four-commander test configuration itself prevented a five-commander demonstration.
- A fresh level-40 victory was verified with the report checked about 2.3 seconds after the recorded battle time; some rewards and casualties remained unknown. Subsequent selection/recovery halted. Live capture and perception still exceed the desired end-to-end timing.
- The integrated launcher has exact counts/ratio settings and per-commander difficulty/level fields with offline tests. Complete current troop data and automated live equip, maintenance, and recalls remain unqualified. The 2022 legacy branch supplies references, not proof of current mechanics.

Support for additional features must not displace these open release gates. Track new requirements and evidence here and in the bug register promptly.

### Owned forts

Use verified owned or authorized forts as sweep bases when nearby targets cannot keep available commanders busy. Prefer the ready commander with the most stamina for the first fort assignment and verify the fort, available capacity, arrival, and local sweep scope. Return, recall, and refill use each commander's current base. The settlement stays in place.

At a fort, keep one original troop type in the native Reinforce formation, including an original slot with zero units and zero reserve. Replace other depleted types with allowed stock that is actually available. Return the commander to the settlement only when the native menu cannot apply a viable reinforcement. Keep other eligible commanders sweeping. This workflow still needs native screen and receipt verification.
