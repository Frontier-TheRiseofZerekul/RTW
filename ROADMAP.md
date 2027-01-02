# Rise to Automate (RTA) — roadmap

**Updated 2027-01-02.** RTA is an optional headless and GUI-driven Android game automation tool. This is the canonical delivery roadmap; [detailed requirements](mob-sweeper/REQUIREMENTS.md), [bug register](BUGS-TO-FIX.md), and [usage](mob-sweeper/README.md) supplement it. The canonical branch is `RTA`; historical 2022 game data lives on `legacy-1.0-data`.

## Current release gate — fix existing functionality before adding more features

**Fix known release blockers through monitored integrated trials. Honor the user's pause and stop controls.** No arbitrary commander ceiling. The user may specify a total/concurrent cap or select Unlimited, meaning all genuinely available eligible slots the game permits. The latest integrated, tested revision and exact effective plan must be reported by the runner; a stale checkout or mixed executable must not silently launch.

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

- The overnight session recorded ten victories and one defeat in its first published evidence checkpoint. Two overlapping outbound marches were sampled overnight, with a peak of three in the wider session. Five simultaneous marches remain unverified.
- Live receipts cover full Select All treatment, six Guardian batches, two native full refills, both Gold Levy modes and a doubled cooldown rollover, and four owned-item recall acceptances. One refilled commander completed another level-45 sweep. Exact alternate Outfit saving, partial treatment under resource shortage, gem recall and fort transfer still need live proof.
- A fresh level-40 report was checked about 2.3 seconds after its recorded battle time. Some rewards and casualties remained unreadable. Recognition, navigation and capture still exceed the requested end-to-end timing. The launcher and headless configuration share troop counts, ratios and per-commander targeting rules with offline coverage.

Support for additional features must not displace these open release gates. Track new requirements and evidence here and in the bug register promptly.

### Owned forts

Use verified owned or authorized forts as sweep bases when nearby targets cannot keep available commanders busy. Prefer the ready commander with the most stamina for the first fort assignment and verify the fort, available capacity, arrival, and local sweep scope. Return, recall, and refill use each commander's current base. The settlement stays in place.

At a fort, keep one original troop type in the native Reinforce formation, including an original slot with zero units and zero reserve. Replace other depleted types with allowed stock that is actually available. Return the commander to the settlement only when the native menu cannot apply a viable reinforcement. Keep other eligible commanders sweeping. This workflow still needs native screen and receipt verification.

## Approved follow-on work

Qualify the existing sweep, return, report, and replenishment cycle first. **Partial** identifies existing RTA behavior the feature can reuse. **Planned** means the feature itself still needs implementation. Each acceptance check applies to the full capability.

### Scheduling, troops, and resources

| Capability | Status and existing evidence | Acceptance |
|---|---|---|
| Stamina forecasting and scheduled regeneration | Partial. Sweep eligibility checks observed commander stamina. | Estimate when a commander will next have enough stamina using observed regeneration. Recheck native stamina when due, continue other ready work while waiting, and update the estimate when a fresh reading differs. Verify the estimate and actual recheck through repeated regeneration cycles. |
| Reserve allocation across armies | Partial. Current refill policy checks individual army capacity and reserve floors. | Allocate named stock across eligible armies to maximize the number combat-ready under the configured composition and priorities. Respect weighted command costs and reserve floors. Verify the allocation against a fixture with a known optimum and confirm that shared stock is reserved and spent once. |
| Predictive training demand | Partial. Battle receipts can record casualties, and the training adapter reads drafts and queue state. | Forecast replacement demand from verified losses, current stock, and expected queue arrivals. Keep unreadable casualties unknown. Recompute after a completed queue or corrected receipt. Verify a training proposal and its resulting stock against named shortages and the configured resource budget. |
| Resource-shortage forecasting | Planned. Current maintenance checks verify native quotes against available resources. | Forecast which resource may run short and when from recent receipts, current balances, and committed jobs. Show the evidence and uncertainty. Defer optional jobs according to configured policy while continuing eligible sweeps. Test a shortage that clears after an observed balance change. |
| Smart speedup selection | Partial. Current maintenance has native quote and speedup policy checks. | Choose a combination that meets the chosen time goal at the best cost under user preferences, verified inventory, and configured caps. Test against fixtures with known best combinations. Verify the exact native timer and debit for each applied speedup. Continue normal progress if no approved option fits. |
| Commander workload balancing | Planned. The scheduler already evaluates commander availability and selection policy. | Use the selected XP or stamina objective to rank eligible commanders, account for active and returning marches, and keep available slots productive. Verify that choices meet the objective across multiple cycles while respecting exclusions, troop readiness, and native stamina. |

### Farming, maps, and reporting

| Capability | Status and existing evidence | Acceptance |
|---|---|---|
| Mob-respawn learning | Partial. The scheduler tracks native search scope and visited targets. | Record observed availability and reappearance by base and coordinate, with sample count and recency. Recheck predicted targets natively before dispatch. Measure verified eligible targets per search against the existing traversal on comparable scopes. |
| Commander-by-mob performance profiles | Partial. Verified battle receipts and comparable-battle matching provide inputs. | Group outcomes and losses by exact commander, mob type and level, and army composition. Preserve sparse and unreadable results, and show the verified sample size. Demonstrate that a changed formation yields a separate comparison and that explicit commander and target policies remain authoritative. |
| Selectable farming objectives | Partial. Session reports include verified reward rates. | Select Mathom coins, gems, a resource type, or XP in the launcher or JSON. Rank eligible work using the selected reward, verified sample counts, and unknown-aware rates. Demonstrate different rankings for different objectives and reconcile gains separately from spend. |
| Interactive farming heatmap | Planned. Search scopes, target coordinates, and confirmed marches provide inputs. | Show productive and depleted areas, verified forts, and current marches. Filter by base and time. Display the last observation and coverage so stale or unobserved areas are visible. Confirm displayed points and counts against native observations and receipt IDs. |
| Historical performance dashboard | Partial. Current reporting stores session metrics and verified battle receipts. | Compare completed sweeps, verified rewards and losses, concurrency, and maintenance across retained runs. Filter by commander, base, and time. Reconcile dashboard totals to unique receipts across restarts and expose missing data. |

### Launch, configuration, and recovery

| Capability | Status and existing evidence | Acceptance |
|---|---|---|
| Saved operating profiles | Planned. The launcher and headless mode share a validated plan. | Save, name, import, and export reusable settings. Round-trip per-commander rules and explicit unlimited values. Require explicit activation and keep session IDs, locks, and receipts out of profile data. |
| Effective configuration preview | Partial. Status carries the loaded plan revision and effective settings. | Preview the effective roster, exclusions, inherited policies, limits, and enabled actions before applying a plan or starting. Mark unknown game state and show which rules produce each value. Verify that the preview matches the runner's accepted settings in GUI and headless use. |
| Live configuration changes | Partial. The headless plan can already reload pause changes. | Apply validated settings at a safe action boundary while retaining runner and order identities. Show the accepted revision and any rejected change. Test an edit during an active march and an invalid edit, preserving committed actions and their policy. Require explicit rebind when the device or account changes. |
| Preflight readiness | Partial. Dry run and startup checks expose build identity and plan errors. | Show effective build, plan, device, and detectable local failures before input. Identify the affected action and what the user can fix. Verify that a local optional failure leaves unrelated work eligible and that a genuine execution blocker is visible. |
| Dynamic screen calibration | Partial. Current recognition uses verified regions and includes replay coverage. | Detect supported resolution, scale, and layout changes and verify geometry against native anchors. Recalibrate at a safe boundary and localize uncertainty to the affected action. Replay changed layouts, including an ambiguous anchor, and verify recognition and input locations across supported configurations. |
| Manual takeover and safe resume | Partial. The plan supports pausing and the runner retains verified order state. | Give the user a clear takeover acknowledgment when RTA input has drained. On resume, identify the current screen and reconcile known orders and queues before further input. Test takeover during an unresolved confirmation and preserve its identity without resubmitting it. |
| Disconnect recovery | Partial. The dispatch journal and screen recovery preserve known work during existing interruptions. | Detect a disconnected or changed game session and recover on the verified game instance. Reconcile known marches and pending confirmations before further input. Inject interruptions before and after Send and verify that an uncertain order stays reserved while independent eligible work can resume. |
| Durable recovery after a script or PC restart | Partial. Dispatch and maintenance journals already retain order and receipt identities. | Restore accepted settings, outstanding orders, queue reservations, and progress from durable state. Test interruption at intent, input, and receipt boundaries, including a host restart. Each confirmed mutation has one receipt, and uncertain actions remain visible pending reconciliation. |
| Automatic diagnostic bundles and replay | Partial. Existing bounded native decision bundles include frames, inputs, and build and plan identity. | Capture a new failure with linked native frames, recognized state, exact revision, plan, input ordering, and timing. Retain an eligible bundle through observer rotation, replay the failure offline, and verify the fix passes the same case. Keep local storage bounded and archive work off the action path. |
