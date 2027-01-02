# RTW sweeper requirements and verification status

One local JSON plan controls the sweeper. OCR and decisions run locally. The game uses its ordinary connection. Purchases, cancellations, and game restriction bypasses are outside the scope. The dry run and deterministic fixtures need no ADB or gameplay.

## Controller and evidence

- Commander selection supports specified, automatic, and hybrid rosters. Named includes reserve slots. Exclusions block dispatch. Explicit include/exclude conflicts and too many named commanders fail validation. A session ID keeps reservations, stamina and runtime caps, and verified losses across restarts. The plan is revalidated at each input.
- The confirmation screen provides the primary risk check for the exact commander and target. The supported label from the previous live test is **Evenly matched**. An unreadable or unsupported label blocks dispatch. Historical comparison uses versioned battles for the same commander, level, army power, mob, mob level, and enemy power. The win threshold uses a conservative lower bound on observed wins, without forecasting combat odds. Verified losses refine eligibility and the remaining budget.
- Optional scoring ranks target classes from comparable verified rewards and elapsed battle time. It can subtract configured resource and troop costs and requires a minimum number of complete receipts. Sparse evidence excludes the candidate. The current army, target, and order are rechecked before Send. If the search cannot qualify a profitable target, the scored run stops.
- A pending dispatch is durable across a lost response, restart, or unknown screen. The scheduler opens other slots only on a positive observation of an independent active march with the exact commander and target. It prevents duplicate commanders and targets. The live reader binds the focused movement card’s commander and destination to the same commander’s on-map countdown. A monitored run confirmed two distinct outbound marches at once. The default concurrency remains one. Higher requests remain subject to exact movement, roster, opponent, and continuation checks.
- Scoped recent empty searches and route observations survive restart with expiry when a session ID is given. Current search and order observations remain authoritative. Status exposes pending actions, reasons for waiting, and battle results. Live report observations verified gems, stone, grain, Commander EXP, Fellowship EXP, and allied wounded and dead. The loss guard uses wounded and dead combined when the chart matches the verified report. Older compatible receipts remain eligible for comparison, with any missing fields still unknown. Ring EXP, Mathom coins, and resource spends still need labelled observations or attributable balance changes.
- The scheduler advances through the client's exact displayed mob result count, checks for changed scope and repeated coordinates, and schedules due reports ahead of waiting for an army. Budgets limit time in the search, order, report, and maintenance phases. Only a recognized scene can authorize automatic navigation recovery. The target is 50 ms for script-controlled work, with any script-controlled interval over 1.5 s treated as a performance defect. The controller records elapsed time, capture, OCR, and ADB input by phase, plus decision-ready-to-input and failed screen observations. Capture and input transport include emulator time. `benchmark_capture.py` measures fresh live capture through a recognized observation. Synthetic fixture timing excludes ADB, OCR, capture, animations, and marches. A monitored two-army test verified distinct outbound orders. Longer unattended throughput and the game/account's actual concurrency limit still need qualification.

## Maintenance and training

- Global and inherited per-commander troop rules support manual allocations, required and excluded types, and exact automatic fill. The planner validates current troops, eligible stock, integer army capacity, per-type and pooled reserve floors, and the remaining refill budget. It refuses impossible fills or removing existing troops. The scheduler can send an otherwise eligible underfilled army for a verified in-town refill inspection before reading any combat quote. It clears refill verification before Send so the returning army needs a fresh check. The Outfit survey reads exact counts for visible reserve cards and the equipped command limit. Full reserve coverage, exact named drafts and saved deltas still need live qualification. The old slider write path is disabled because it could save an approximate quantity.
- The Apothecary adapter defaults to the game's Select all control. It checks wound quantities across overlapping roster views when necessary and requires an exact grain quote. Include and exclude settings support treating only specified troop types. Receipt proof uses the same selected troop quantities and aggregate active job. The owned speedup adapter checks visible inventory, session limits, the treatment clock and the inventory decrement. Rounded wallet readings supply conservative reserve floors. The receipts preserve the quoted cost and record that the wallet delta is unverified.
- Heal All acceptance requires the game's current Select All result, verified wound rows and quantities, an idle treatment queue, and an exact settled quote. Record discrepancies with the calculated command weight for diagnosis. When the full quote exceeds available grain, the reserve floor or the session budget, find the maximum permitted partial treatment using fresh native quotes. Verify the exact partial draft and accepted receipt, then leave the remaining wounded troops for the next treatment. Apply eligible troop restrictions to the native draft without substituting approximate unit counts.
- An empty search, busy queue, unavailable stock or unaffordable quote defers only the affected task. Recover a transient screen once using fresh recognized evidence, then continue other eligible work if the shared screen is usable. A possibly submitted action holds its original reservation and awaits verification. Control, ownership and observer integrity failures stop game inputs.
- The Barracks adapter reads the named troop and stock, pairs it with an exact slider and the game's first idle queue, verifies the itemized draft and confirms the same troop, quantity and active position after submit. Tests replay a training draft and its separate named-card and countdown receipts. The scheduler persists each verified queue timer and reads that queue again at expiry. The planner supports roster-driven demand once it is supplied by a verified observer. Automatic demand discovery still needs a live reader.
- Refill applies the same `Guardian` identity to the displayed `Guardian` card and the configured alias `Guardians`. Reserve floors and exclusions use that identity, and duplicate aliases in one stock observation are rejected. A known busy Barracks card does not block a later configured troop with a verified idle card. Queue ownership, exact quotes and caps still apply.
- Automatic refill finds an exact fit using the fewest reserve troops. The mixed solver's work is bounded by the number of eligible types and command slots. In a synthetic offline test with 12 eligible troop types, median planning time was 29 ms at 6,600 command and 645 ms at the supported ceiling of 100,000 command. These measurements exclude reading the game and submitting a refill.
- Percentage refill applies a separate, named allocation policy. The allocator uses verified command costs, current troop counts and available stock to find the closest whole-unit mix that fills exact command capacity. It preserves troops already present, enforces reserves and budget, and reports the requested shares and the resulting units and command separately. A failed search or an unverified draft blocks submission.
- The experimental `--live-maintenance` flag enables maintenance in the continuous runner. Current battle receipts and available sweep orders take priority. Each maintenance visit handles one due task during idle time or prepares an army when another ready commander cannot dispatch. Active jobs schedule their own follow-up. The runner verifies the plan and current preview and records an intent before submitting. An unresolved maintenance intent reserves its resources and any affected commander and blocks additional maintenance submissions. Independent armies can still sweep from a verified game screen on the same emulator. Live qualification requires a supervised run.

## Live qualification and remaining gates

The monitored checks used the background BlueStacks Desktop connection and ordinary game actions. Exact account data and action evidence stay local.

For the next supervised maintenance run, enable healing alone at a zero occupancy threshold with an explicit grain cap and reserve. Leave troop restrictions empty to use Select All. Check the named wounded rows and exact quote from the current draft, then match the active treatment to that selection. A newly verified positive wound count brings forward a previously empty Apothecary check and leaves active treatment timers intact. The battle total alone does not identify the current wounded rows or the price.

| Capability | Live evidence | Remaining gate |
| --- | --- | --- |
| Sweep and parallel marches | A serialized sweep produced an exact battle receipt. A second monitored run confirmed two different outbound commanders, destinations and countdowns, with both reports matched. The game can display a sweep under a power-land list label. | Qualify longer unattended operation and recovery across reconnects. The outcome only counts when the report matches the saved order. |
| Training | A real Guardian batch confirmed the draft, itemized costs, its queue timer, and the exact reserve gain after completion. The other queues stayed idle. Offline tests also verify that an unreadable earlier queue blocks drafting and that exact busy timers from one panel read defer checks for other designated queues. | Exercise the automated selector, enqueue, active position and stock readback using one worthwhile configured batch. Verify the exit to the map and the next check at expiry. |
| Healing and owned speedups | A full batch entered treatment. Owned treatment items reduced the timer, and the explicit no-wounded message confirmed completion. A later treatment still showed an active job at zero. Two saved Select All drafts contained 110 and 214 troops and showed 1.19/200 and 2.23/200 command points respectively. Both contained nine Knights at two hundredths of a command point each. The complete named roster now reconciles to the weighted gauge in replay, including the latest 2,292-grain, 9:33 draft. | Verify the exact quote and active treatment rows on the integrated runner, then verify the next check at expiry. |
| Gold Levy | The saved settlement view shows the Gold Levy entry. Tests use simulated free and doubled offers to check claim counts, exact gold and gem receipts, and restart recovery. | Capture the open Gold Levy panel with availability and reset information, a free quote, a doubled quote with an exact gem cost, and the matching receipt. The automated claim adapter needs those observations before live use. |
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

For a percentage mix, use the full `ratios` map. Set `ratio_basis` to `command` for shares of weighted command.

```json
{
  "troops": {
    "ratios": {"Militia": 32, "Guardian": 29, "Dwarven Footmen": 39},
    "ratio_basis": "headcount",
    "reserves": {"Militia": 1500},
    "commanders": {
      "Balin": {"ratios": {"Dwarven Footmen": 100}}
    }
  }
}
```

Percentages must be positive and sum to exactly 100, with up to two decimal places. `headcount` is the default and rounds the ideal unit counts implied by the percentages and known command costs. `command` rounds the ideal shares of command capacity. The closest feasible mix minimizes total absolute deviation in the selected basis from those ideal quantities. Equal scores resolve deterministically. The allocator keeps at least one of each selected type, never adds an unlisted type, and refuses an army that already contains unlisted troops. An override with a new ratio map replaces the whole map and inherits the basis unless it specifies a new one. Use `"ratios": {}` in an override to switch an inherited ratio back to manual or automatic allocation. Reserve floors and restrictions still apply.

The launcher integration can use `troop_roster.troop_roster_view` with normalized Outfit and Barracks observations for the selected commander. The observation carries `commander`, `observed_at`, exact `capacity`, named `army`, named `stock`, `command_cost`, `eligible`, and `complete_roster`. The helper returns only observed names in `rows`, labels stale and partial observations, and leaves unknown fields unset. Pass final troop counts as `desired` in manual mode. In ratio mode pass an empty `desired` and the verified session budget as `refill_remaining`. The view uses the same allocator and returns exact projected units, command and an explicit failure reason. Current coverage from the game is partial. A complete, current catalog of verified command costs and a named refill submission screen still need live integration.

- `start.bat --dry-run` validates the current plan.
- `start.bat --status` reads the report once. `start.bat --watch-status` displays updates.
- `start.bat --inspect-battle` and `start.bat --inspect-maintenance` read already open game panels without sending inputs. Open Conscript to see the four queue positions.
- `python -m unittest` runs the deterministic fixture suite.
- `python benchmark_replay.py` measures the local dispatch and report path on sanitized fake game observations.

The following optional PowerShell check replays previously captured screens. Set the variable to the local directory with the saved `barracks.png`, `train_*.png`, `heal_*.png` and `qualification_*_heal_*.png` frames.

```powershell
$env:RTW_MAINTENANCE_FIXTURES = 'D:\path\to\saved\maintenance\frames'
.\.venv\Scripts\python.exe -m unittest test_maintenance_live -v
```

The replays use local OCR and a simulated device. They require no Android connection. Keep raw account captures and live ledgers outside Git.

Fourteen cold OCR comparisons on seven saved Apothecary frames matched on treatment state, exact grain quote and duration. A shared footer read reduced median OCR time from 629 ms to 330 ms and p95 from 1,469 ms to 355 ms. OCR calls fell from 40 to 14. This measures saved-frame recognition. The latest recorded Android capture median was 956 ms. A supervised run is still needed to measure full maintenance dwell after these changes.
