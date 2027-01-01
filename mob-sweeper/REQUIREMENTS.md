# RTW sweeper requirements and verification status

One local JSON plan controls the sweeper. OCR and decisions run locally. The game uses its ordinary connection. Purchases, cancellations, and game restriction bypasses are outside the scope. The dry run and deterministic fixtures need no ADB or gameplay.

## Controller and evidence

- Commander selection supports specified, automatic, and hybrid rosters. Named includes reserve slots. Exclusions block dispatch. Explicit include/exclude conflicts and too many named commanders fail validation. A session ID keeps reservations, stamina and runtime caps, and verified losses across restarts. The plan is revalidated at each input.
- The confirmation screen provides the primary risk check for the exact commander and target. The supported label from the previous live test is **Evenly matched**. An unreadable or unsupported label blocks dispatch. Historical comparison uses versioned battles for the same commander, level, army power, mob, mob level, and enemy power. The win threshold uses a conservative lower bound on observed wins, without forecasting combat odds. Verified losses refine eligibility and the remaining budget.
- Optional scoring ranks target classes from comparable verified rewards and elapsed battle time. It can subtract configured resource and troop costs and requires a minimum number of complete receipts. Sparse evidence excludes the candidate. The current army, target, and order are rechecked before Send. If the search cannot qualify a profitable target, the scored run stops.
- A pending dispatch is durable across a lost response, restart, or unknown screen. The scheduler opens other slots only on a positive observation of an independent active march with the exact commander and target. It prevents duplicate commanders and targets. The current live reader cannot bind generic minimap timers to an exact commander and destination. Multiple marches have been exercised with synthetic positive observations only. Live dispatch remains serialized until the march reader is qualified.
- Scoped recent empty searches and route observations survive restart with expiry when a session ID is given. Current search and order observations remain authoritative. Status exposes pending actions, reasons for waiting, and battle results. Live report observations verified gems, stone, grain, Commander EXP, Fellowship EXP, and allied wounded and dead. The loss guard uses wounded and dead combined when the chart matches the verified report. Older compatible receipts remain eligible for comparison, with any missing fields still unknown. Ring EXP, Mathom coins, and resource spends still need labelled observations or attributable balance changes.
- The controller records decision-ready-to-input, screen readiness, capture transport, decoding, OCR, and inter-input times separately. The 50 ms normal and p95 goal applies to input dispatch after a safe decision. `benchmark_capture.py` measures fresh live capture through a recognized map or report observation. It leaves settings and game state alone. Synthetic fixture timing excludes ADB, OCR, capture, animations, and marches. A full live gameplay loop still needs qualification.

## Maintenance and training

- Global and inherited per-commander troop rules support manual allocations, required and excluded types, and exact automatic fill. The planner validates current troops, eligible stock, integer army capacity, per-type and pooled reserve floors, and the remaining refill budget. It refuses impossible fills or removing existing troops. A commander selected automatically must first pass the normal dispatch checks. The controller then reserves the slot and hands the exact commander to refill. Both named and automatic commanders require a verified in-town preview. The controller clears refill verification before Send so the returning army must be checked again. The live Outfit reader sees exact counts for some visible cards and the equipped command limit. Full reserve coverage, exact named army composition and saved deltas still need live qualification.
- Healing planning requires verified occupancy at the configured threshold, healing costs, protected reserves, and a spend cap. Owned speedups require a verified active heal, known remaining time and inventory, an item reserve, and a session limit. The read-only Apothecary observer can report occupancy, displayed grain cost and duration, and individual draft rows with a readable troop label and matching quantities. Full selection, exact stock, and individual job and speedup receipts still need live qualification.
- Training supports designated queues, priorities, includes and excludes, explicit quantities, and demand-driven batches. The scheduler persists each verified queue timer and reads that queue again at expiry. An authoritative free-slot observation and verified costs and reserves are required to plan a batch. When an adapter supplies a verified minimum batch, the planner skips quantities below it without raising the order past its budget. An exact new job ID, troop, quantity, and cost are required to verify the enqueue. The read-only observer reports aggregate Conscript and Hire counts, explicit idle slots by position, and an unsubmitted draft's quantity and duration when the queue preview agrees with the troop slider. Stable queue and job identifiers, running timers, exact inventory, and the resulting queue change still need live qualification.
- Fixtures exercise the runner's shared maintenance and sweep scheduling. Verified active jobs defer their own queue or healing checks. Due work can run while an independently verified march occupies a slot. The controller attempts at most one verified maintenance submission before yielding to the sweep loop. It checks plan revision and preview freshness, writes an intent before submitting, and blocks further actions until an uncertain submission has an exact receipt. The same journal restores timers and session spend after restart. Pending work must be reconciled and the sweep screen verified before returning to the map. Live input adapters remain unavailable until their preview and receipt observations are qualified.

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

### Capped live qualification results

The checks used BlueStacks Desktop in the background. No orders were submitted and no stamina, resources, owned items, or premium currency were spent.

| Capability | Live evidence | Remaining gate |
| --- | --- | --- |
| Independent marches | A sweep preview bound the exact commander and target to a 20-stamina order, a 3m 21s travel estimate, and **Evenly matched**. The inspected remote army card had coordinates and no active march timer. The follow-up check found no durable comparable receipt and no reports under the game's **Mobs** filter. The loss guard blocked a serialized send. | Verify a comparable mob battle with readable losses before sending under the current guard. For concurrency, observe two active sweeps with exact commanders, destinations, and timers, then match both to battle reports. |
| Training | The Conscript view showed four individually idle slots. The smallest selected Militia draft was 50 units, with 40s displayed and costs of 700 wood, 900 ore, 1,200 grain, and zero gold. The draft was discarded and all four slots were rechecked. | An existing active queue can supply stable identity and running-timer evidence. A submission test needs separately approved caps for a quantity the client offers. |
| Healing | The Apothecary showed 0/1 active treatments. The smallest nonzero Herald draft observed had 10 Heralds, 100 grain, and a 25s timer. | A verified one-Herald draft within the cap or separately approved higher limits, then an exact queue or completion receipt. |
| Owned healing speedup | No active treatment was available. | A matching active treatment and a readable inventory of the exact owned item are needed to verify application and the remaining reserve. |
| Refill | Outfit showed zero unassigned T1 Militia. The inspected in-town army showed a full 73/73 command gauge. | At least 1,001 unassigned Militia before refill, observable free capacity and exact before-and-after counts. |
| Rewards | Two tooltips on the same historical land-battle report confirmed 39,988 Commander EXP and 3,998 Fellowship EXP. The report also showed 72 gems. The reusable reader matched both EXP tiles on two other historical victories. These reports qualify the visual reader and do not establish mob sweep earnings or combat history. | Find a labelled Mathom coin or Ring EXP observation tied to an exact report. Unreadable reward types remain unknown. |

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
