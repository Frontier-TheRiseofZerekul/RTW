# RTW sweeper requirements and verification status

One local JSON plan controls the sweeper. OCR and decisions run locally. The game uses its ordinary connection. Purchases, cancellations, and game restriction bypasses are outside the scope. The dry run and deterministic fixtures need no ADB or gameplay.

## Controller and evidence

- Commander selection supports specified, automatic, and hybrid rosters. Named includes reserve slots. Exclusions block dispatch. Explicit include/exclude conflicts and too many named commanders fail validation. A session ID keeps reservations, stamina and runtime caps, and verified losses across restarts. The plan is revalidated at each input.
- The confirmation screen provides the primary risk check for the exact commander and target. The supported label from the previous live test is **Evenly matched**. An unreadable or unsupported label blocks dispatch. Historical comparison uses versioned battles for the same commander, level, army power, mob, mob level, and enemy power. The win threshold uses a conservative lower bound on observed wins, without forecasting combat odds. Verified losses refine eligibility and the remaining budget.
- Optional scoring ranks target classes from comparable verified rewards and elapsed battle time. It can subtract configured resource and troop costs and requires a minimum number of complete receipts. Sparse evidence excludes the candidate. The current army, target, and order are rechecked before Send. If the search cannot qualify a profitable target, the scored run stops.
- A pending dispatch is durable across a lost response, restart, or unknown screen. The scheduler opens other slots only on a positive observation of an independent active march with the exact commander and target. It prevents duplicate commanders and targets. The current live reader cannot bind generic minimap timers to an exact commander and destination. Multiple marches have been exercised with synthetic positive observations only. Live dispatch remains serialized until the march reader is qualified.
- Scoped recent empty searches and route observations survive restart with expiry when a session ID is given. Current search and order observations remain authoritative. Status exposes pending actions, reasons for waiting, and battle results. The sampled live report verified amounts for gems, stone, grain, and allied wounded and dead. The loss guard uses their combined count when the chart matches the verified report. Older compatible receipts remain eligible for comparison, with any missing fields still unknown. The sampled display did not verify the XP types, Mathom coins, or resource spends.
- The controller records decision-ready-to-input, screen readiness, capture, OCR, and inter-input times separately. The 50 ms normal and p95 goal applies to input dispatch after a safe decision. Synthetic fixture timing excludes real ADB, OCR, capture, animations, and marches. Existing map navigation has settling delays that still need full-loop profiling.

## Maintenance and training

- Global and inherited per-commander troop rules support manual allocations, required and excluded types, and exact automatic fill. The offline planner validates current troops, eligible stock, integer army capacity, per-type and pooled reserve floors, and the remaining refill budget. It refuses impossible fills or removing existing troops. Live mutation needs qualified before/after observations of troop identity, reserves, and capacity.
- Healing planning requires verified occupancy at the configured threshold, healing costs, protected reserves, and a spend cap. Owned speedups require a verified active heal, known remaining time and inventory, an item reserve, and a session limit. Read-only inspection can verify occupancy and the displayed grain cost and duration of an unsubmitted treatment. It leaves rounded inventory out of the result. Live treatment still requires verified exact selection and stock, individual job or speedup observations, and durable action receipts.
- Training supports designated queues, priorities, includes and excludes, explicit quantities, and demand-driven batches. Timers schedule a fresh read. Only an authoritative free-slot observation and verified costs and reserves permit an enqueue plan. An exact new job ID, troop, quantity, and cost are required to verify the enqueue. An ambiguous attempt cannot yield another. A read-only adapter can distinguish aggregate Conscript and Hire queue counts. Live access still needs individual queue and job identifiers, reliable timers, cost and inventory readings, and a durable training journal.
- Training, automatic refill, troop composition changes, and apothecary actions are offline planners and fixtures. The runner pauses if requested under the new plan until their live screen adapters are qualified. Existing legacy outfit jobs still run as an opt-in when no new troop policy is present.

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
