# RTW sweeper requirements and verification status

One local JSON plan controls the sweeper. OCR and decisions run locally. The game uses its ordinary connection. Purchases, cancellations, and game restriction bypasses are outside the scope. The dry run and deterministic fixtures need no ADB or gameplay.

## Controller and evidence

- Commander selection supports specified, automatic, and hybrid rosters. Named includes reserve slots. Exclusions block dispatch. Explicit include/exclude conflicts and too many named commanders fail validation. A session ID keeps reservations, stamina and runtime caps, and verified losses across restarts. The plan is revalidated at each input.
- The confirmation screen provides the primary risk check for the exact commander and target. The supported label from the previous live test is **Evenly matched**. An unreadable or unsupported label blocks dispatch. Historical comparison uses versioned battles for the same commander, level, army power, mob, mob level, and enemy power. The win threshold uses a conservative lower bound on observed wins, without forecasting combat odds. Verified losses refine eligibility and the remaining budget.
- Optional scoring ranks target classes from comparable verified rewards and elapsed battle time. It can subtract configured resource and troop costs and requires a minimum number of complete receipts. Sparse evidence excludes the candidate. The current army, target, and order are rechecked before Send. If the search cannot qualify a profitable target, the scored run stops.
- A pending dispatch is durable across a lost response, restart, or unknown screen. The scheduler opens other slots only on a positive observation of an independent active march with the exact commander and target. It prevents duplicate commanders and targets. The current live reader cannot bind generic minimap timers to an exact commander and destination. Multiple marches have been exercised with synthetic positive observations only. Live dispatch remains serialized until the march reader is qualified.
- Scoped recent empty searches and route observations survive restart with expiry when a session ID is given. Current search and order observations remain authoritative. Status exposes pending actions, reasons for waiting, and battle results. The sampled live report verified amounts for gems, stone, grain, and allied wounded and dead. The loss guard uses their combined count when the chart matches the verified report. Older compatible receipts remain eligible for comparison, with any missing fields still unknown. The sampled display did not verify the XP types, Mathom coins, or resource spends.
- The controller records decision-ready-to-input, screen readiness, capture transport, decoding, OCR, and inter-input times separately. The 50 ms normal and p95 goal applies to input dispatch after a safe decision. `benchmark_capture.py` measures fresh live capture through a recognized map or report observation. It leaves settings and game state alone. Synthetic fixture timing excludes ADB, OCR, capture, animations, and marches. A full live gameplay loop still needs qualification.

## Maintenance and training

- Global and inherited per-commander troop rules support manual allocations, required and excluded types, and exact automatic fill. The planner validates current troops, eligible stock, integer army capacity, per-type and pooled reserve floors, and the remaining refill budget. It refuses impossible fills or removing existing troops. The refill transaction currently requires a named commander. Automatic roster integration still needs a handoff from the verified scheduler. The live Outfit reader sees exact counts for some visible cards and the equipped command limit. Full reserve coverage, exact named army composition and saved deltas still need live qualification.
- Healing planning requires verified occupancy at the configured threshold, healing costs, protected reserves, and a spend cap. Owned speedups require a verified active heal, known remaining time and inventory, an item reserve, and a session limit. Read-only inspection can verify occupancy and the displayed grain cost and duration of an unsubmitted treatment. It leaves rounded inventory out of the result. Live treatment still requires verified exact selection and stock, individual job or speedup observations, and durable action receipts.
- Training supports designated queues, priorities, includes and excludes, explicit quantities, and demand-driven batches. Timers schedule a fresh read. Only an authoritative free-slot observation and verified costs and reserves permit an enqueue plan. An exact new job ID, troop, quantity, and cost are required to verify the enqueue. An ambiguous attempt cannot yield another. A read-only adapter can distinguish aggregate Conscript and Hire queue counts. Live access still needs individual queue and job identifiers, reliable timers, cost and inventory readings, and a durable training journal.
- The runner's maintenance state machine exercises refill, training, healing and owned speedups with injected fixture adapters. It rechecks plan revision and preview freshness, writes an intent before submitting, and blocks all input on a pending action without its qualified adapter. A receipt requires an exact matching observation. Durable session counters enforce configured reserves and budgets after restart. The live input adapters still need exact phase-specific screen readers and verification. Unqualified maintenance stays unavailable. Existing legacy explicit outfit jobs remain separate.

## Smallest next live qualification

Use already active queues, a previously earned labelled reward, or concurrent marches started by the player whenever those observations can answer the question. An action in the table requires separate approval. Each test stops after a verified receipt or the first ambiguous response. Currency purchases and game premium spends have a cap of zero. If a required preview, reserve, identity, or after-state is unreadable, stop at that point.

| Capability | Proposed cap | Expected proof |
| --- | --- | --- |
| Independent marches | At most two marches, up to 20 stamina each, if the labelled identities are already readable | Two different commanders and destinations persist independently, each with a timer and matching battle report |
| Training | One Militia in one verified free queue. Up to 25 each of wood, stone, ore and grain. Zero gold and premium currency | Same queue shows a new identifiable one-unit job and its timer. Record the exact itemized spend and the subsequent return to a verified free state |
| Healing | One Herald. Up to 10 grain and zero of every other resource | Exact unit and cost in the draft, then the same treatment queue shows a new identifiable one-unit job |
| Owned healing speedup | One item of at most 60 seconds on an already active treatment. At least two items of that exact type remain | Item count drops by one and the game records the application to the same treatment job |
| Refill | One T1 Militia added to an in-town army with free capacity, with at least 1,000 unassigned Militia left. Zero resource spend | Read the exact commander, complete stock and targeted army before and after. Only the chosen army slot and matching reserve count change |
| XP and Mathom coins | Read an existing report or reward panel. Zero game resources | An explicit reward-type label or an independently verified matching balance change for the same report |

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
- `start.bat --inspect-battle` and `start.bat --inspect-maintenance` read already open game panels without sending inputs.
- `python -m unittest` runs the deterministic fixture suite.
- `python benchmark_replay.py` measures the local dispatch and report path on sanitized fake game observations.
