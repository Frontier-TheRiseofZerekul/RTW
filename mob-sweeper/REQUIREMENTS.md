# RTW sweeper requirements and verification status

One local JSON plan controls the sweeper. OCR and decisions run locally. The game uses its ordinary connection. Purchases, cancellations, and game restriction bypasses are outside the scope. The dry run and deterministic fixtures need no ADB or gameplay.

## Controller and evidence

- Commander selection supports specified, automatic, and hybrid rosters. Named includes reserve slots. Exclusions block dispatch. Explicit include/exclude conflicts and too many named commanders fail validation. A session ID keeps reservations, stamina and runtime caps, and verified losses across restarts. The plan is revalidated at each input.
- The confirmation screen provides the primary risk check for the exact commander and target. The supported label from the previous live test is **Evenly matched**. An unreadable or unsupported label blocks dispatch. Historical comparison uses versioned battles for the same commander, level, army power, mob, mob level, and enemy power. The win threshold uses a conservative lower bound on observed wins, without forecasting combat odds. Verified losses refine eligibility and the remaining budget.
- Optional scoring ranks target classes from comparable verified rewards and elapsed battle time. It can subtract configured resource and troop costs and requires a minimum number of complete receipts. Sparse evidence excludes the candidate. The current army, target, and order are rechecked before Send. If the search cannot qualify a profitable target, the scored run stops.
- A pending dispatch is durable across a lost response, restart, or unknown screen. The scheduler opens other slots only on a positive observation of an independent active march with the exact commander and target. It prevents duplicate commanders and targets. The live reader binds the focused movement card’s commander and destination to the same commander’s on-map countdown. A monitored run confirmed two distinct outbound marches at once. The default concurrency remains one. Higher requests remain subject to exact movement, roster, opponent, and continuation checks.
- Scoped recent empty searches and route observations survive restart with expiry when a session ID is given. Current search and order observations remain authoritative. Status exposes pending actions, reasons for waiting, and battle results. Live report observations verified gems, stone, grain, Commander EXP, Fellowship EXP, and allied wounded and dead. The loss guard uses wounded and dead combined when the chart matches the verified report. Older compatible receipts remain eligible for comparison, with any missing fields still unknown. Ring EXP, Mathom coins, and resource spends still need labelled observations or attributable balance changes.
- The scheduler advances through the client's exact displayed mob result count, checks for changed scope and repeated coordinates, and schedules due reports ahead of waiting for an army. Budgets limit time in the search, order, report, and maintenance phases. Only a recognized scene can authorize automatic navigation recovery. The controller records decision-ready-to-input, screen readiness, capture transport, decoding, OCR, and inter-input times separately. The 50 ms normal and p95 goal applies to input dispatch after a safe decision. `benchmark_capture.py` measures fresh live capture through a recognized map or report observation. It leaves settings and game state alone. Synthetic fixture timing excludes ADB, OCR, capture, animations, and marches. The three-commander trial verified automated orders and matched battle reports. The separate monitored two-army test verified overlap. Longer unattended throughput and the game/account's actual concurrency limit still need qualification.

## Maintenance and training

- Global and inherited per-commander troop rules support manual allocations, required and excluded types, and exact automatic fill. The planner validates current troops, eligible stock, integer army capacity, per-type and pooled reserve floors, and the remaining refill budget. It refuses impossible fills or removing existing troops. A commander selected automatically must first pass the normal dispatch checks. The controller then reserves the slot and hands the exact commander to refill. Both named and automatic commanders require a verified in-town preview. The controller clears refill verification before Send so the returning army must be checked again. The live Outfit reader sees exact counts for some visible cards and the equipped command limit. Full reserve coverage, exact named army composition and saved deltas still need live qualification.
- Healing planning requires verified occupancy at the configured threshold, healing costs, protected reserves, and a spend cap. Owned speedups require a verified active heal, known remaining time and inventory, an item reserve, and a session limit. The read-only Apothecary observer reports occupancy, an exact draft cost when readable, readable draft rows, the aggregate active timer, and the explicit empty-wounded message. Treatment Speed+ inspection exposes labelled owned items paired with their displayed counts. Automatic treatment still needs exact selection, costs, stock, and durable job evidence.
- Training supports designated queues, priorities, includes and excludes, explicit quantities, and demand-driven batches. The scheduler persists each verified queue timer and reads that queue again at expiry. An authoritative free-slot observation and verified costs and reserves are required to plan a batch. When an adapter supplies a verified minimum batch, the planner skips quantities below it without raising the order past its budget. An exact new job ID, troop, quantity, and cost are required to verify the enqueue. The read-only observer reports aggregate Conscript and Hire counts, explicit idle slots and running timers by labelled position, and an unsubmitted draft's quantity and duration when the queue preview agrees with the troop slider. A real queue timer and completed stock increment were observed. Stable automatic job identity and unique queue receipts still need live qualification.
- Fixtures exercise the runner's shared maintenance and sweep scheduling. Verified active jobs defer their own queue or healing checks. Due work can run while an independently verified march occupies a slot. The controller attempts at most one verified maintenance submission before yielding to the sweep loop. It checks plan revision and preview freshness, writes an intent before submitting, and blocks further actions until an uncertain submission has an exact receipt. The same journal restores timers and session spend after restart. Pending work must be reconciled and the sweep screen verified before returning to the map. Live input adapters remain unavailable until their preview and receipt observations are qualified.

## Live qualification and remaining gates

The monitored checks used the background BlueStacks Desktop connection and ordinary game actions. Exact account data and action evidence stay local.

| Capability | Live evidence | Remaining gate |
| --- | --- | --- |
| Sweep and parallel marches | A serialized sweep produced an exact battle receipt. A second monitored run confirmed two different outbound commanders, destinations and countdowns, with both reports matched. The game can display a sweep under a power-land list label. | Qualify longer unattended operation and recovery across reconnects. The outcome only counts when the report matches the saved order. |
| Training | A real Guardian batch confirmed the draft, the itemized wood, ore and grain costs, its queue timer, and the exact reserve gain after completion. The other three queues stayed idle. | Establish durable automatic job identity and authenticate stock, exact spend and selector state before automatic enqueue. |
| Healing and owned speedups | A full batch entered treatment. Owned treatment items reduced the timer, and the explicit no-wounded message confirmed completion. A later treatment could still be active with a zero timer. | Recheck timed work after leaving the Apothecary, use exact cost evidence even when the UI rounds large values, and qualify the unattended submission adapter. |
| Refill | A single-type army reached capacity and the exact gain left the Barracks reserves. The immediate Outfit reserve display was stale. | Bind fresh named composition and authoritative reserve deltas to automatic allocations, including mixed and custom compositions. |
| Return speedups | Return speedup settings are shared by JSON and the launcher. Offline fixtures require a verified return, an exact item, reserve and usage limits, and a matching countdown and inventory receipt. | A live return speedup adapter still needs qualification. Outbound marches do not qualify. |
| Rewards | The normal reader verifies Commander EXP and Fellowship EXP on sweep reports. A reward tooltip labelled one icon Mathom Medal. This item is recorded separately from Mathom coins and the tooltip did not give its quantity. | Add missing reward amounts only when they can be tied to an exact report. |

## Examples and local commands

The paused [expanded plan](plan.expanded.example.json) reserves two commander slots and can fill three others with eligible commanders. Setting `auto_fill` to false leaves only explicit includes. An empty include list with `auto_fill` enabled makes all slots available for eligible automatic choices. Existing `sweep` entries can override included commanders' rules.

An example troop policy with a manual allocation and automatic fill:

```json
{
  "troops": {
    "include": ["Militia"],
    "exclude": ["Archer"],
    "manual": {"Militia": 500},
    "auto_fill": true,
    "reserves": {"Militia": 1500},
    "global_reserve": 2000,
    "commanders": {
      "Balin": {"include": ["Dwarven Footmen"], "reserves": {"Dwarven Footmen": 1000}}
    }
  }
}
```

- `start.bat --dry-run` validates the current plan.
- `start.bat --status` reads the report once. `start.bat --watch-status` displays updates.
- `start.bat --inspect-battle` and `start.bat --inspect-maintenance` read already open game panels without sending inputs. Open Conscript to see the four queue positions.
- `python -m unittest` runs the deterministic fixture suite.
- `python benchmark_replay.py` measures the local dispatch and report path on sanitized fake game observations.
