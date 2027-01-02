# RTA (Rise to Automate)

RTA is a local Windows automation tool for LOTR: Rise to War through Android Debug Bridge (ADB). The runner uses local OCR and a validated plan. No AI account, API key, or AI credits are required. RTW still uses its normal game connection.

## Quick start

1. Get the `RTA` branch of this repository and open the `mob-sweeper` folder. Run `install.bat`. The launcher needs standard Python with Tk support. The console runner can work without Tk.
2. Open RTW on the world map with English text and a landscape 16:9 game view. In BlueStacks Desktop, open **Settings → Advanced**, enable the loopback Android connection, and save. Use the port shown in your instance. [BlueStacks Desktop ADB setup](https://support.bluestacks.com/hc/en-us/articles/50160237316237-How-to-Use-BlueStacks-Desktop-with-AI-Agents).
3. Open `RTA.bat` if you want the settings window. Enter your ADB executable, serial, and any custom local ADB server port in **Connection**. Use `check.bat` to check screen recognition without tapping the game. The launcher does not appear when you start the console runner.
4. In **Commanders**, select the roster and limits. Click **Save**, then **Dry run** to validate. If the plan is paused, use **Resume** when ready. **One sweep** attempts at most one dispatch and waits for its matching battle report. **Start** runs continuously. Use automation only where your server permits it.

### BlueStacks Desktop and other ADB connections

For BlueStacks Desktop on Windows, point to its bundled `HD-Adb.exe` inside the Desktop installation. On a typical install this is `C:\Program Files\BlueStacks_polar\HD-Adb.exe`. Use the Desktop loopback serial shown in Settings, such as `127.0.0.1:6610`, and set the ADB server port to `5038` when using the isolated Desktop ADB server. The ADB server port and Android serial port are distinct. Pin the exact executable and serial when more than one emulator is installed. Setting the package explicitly can help when the Android package name lacks `lotr`. The emulator must stay running.

Other emulators with working ADB may be discovered automatically. Pin their executable and serial if discovery selects the wrong instance. BlueStacks Desktop is the connection used for the read-only qualification below. Keep the game client in the same language, scale, and aspect ratio while it runs. Play in a different Android instance while the sweeper has control of this one.

## Launcher

The existing `settings.bat` and `start.bat` entry points are also supported. The launcher shows the build it opened and checks the runner's source and Python executable on every start. Reopen the launcher after an update. Activity and `--status` show the runner's checkout, effective plan, connection settings and their hashes. Activity labels historical results and waits for a matching run before showing live status. A Git checkout must be clean. Before connecting to the game for actions, the runner checks the current `origin` RTA branch and requires it in the local build's history. Dry run and status remain local. For a supervised rollout, pass `--expect-revision FULL_SHA` to pin the tested commit. Use `update.bat` between runs to fetch updates. The updater holds the runner lock, and source changes detected during a run stop the process.

Run `RTA.bat` explicitly to open the black-and-gold window. Opening it only reads local files. Saving, reloading, viewing status, and running a dry run do not tap the game.

| Tab | What you can configure |
| --- | --- |
| Commanders | Named and excluded commanders, automatic fill, march slots, and per-commander target levels and encounter difficulty |
| Risk & rewards | Allowed difficulty, comparable battle requirements, loss limits, reward weights, stamina and runtime caps |
| Troops | Global and commander-specific inclusion, exclusion, manual counts, reserves, and refill planning |
| Apothecary | Occupancy threshold, healing budgets, and owned speedup limits |
| Barracks | Designated training queues, allowed troop types, priorities, batch sizes, reserves, and spend limits |
| Gold Levy | Automatic claims, optional gem doubling, session limits, and gem reserve |
| Connection | ADB routing, OCR width, capture mode, search range and retry settings |
| Activity | Last reported state, verified rewards and XP, timers, unresolved actions, and skip reasons |
| JSON | The same validated plan and config as raw JSON for advanced edits |

The top of the window shows Mathom coins, gems, and verified sweeps. **Add**, **Edit**, **Remove**, and **Move up** manage lists. **Save** validates the current form or JSON view and uses the same local files as console mode. **Reload** adopts changes made by another editor. Validation errors appear in the window. Closing the settings window does not cancel a running job.

**Pause** saves a pause instruction to the plan. **Resume** removes it. Neither recalls an army already dispatched. **Stop** asks the runner launched by this window to exit after its current operation reaches an input boundary. Stopping does not delete unresolved march information.

**Read open panel** works in the Troops, Apothecary, and Barracks tabs. Open Outfit, Apothecary, Barracks, or Conscript in Android first. The Outfit reader shows the commander, command capacity, and exact counts it can read from visible reserve cards. It marks the list partial. The maintenance readers show occupancy, exact visible draft costs and countdowns, and the separate Conscript queue positions when their labels are readable. In **Activity**, **Read open battle** reads the open summary or its **Total → Overview** casualty chart. With an EXP tooltip open, it checks the labelled gain against the corresponding tile. The inspections use the saved connection settings and leave unsaved edits intact.

The Troops, Apothecary, and Barracks tabs save the same settings used by the headless runner. The experimental Apothecary and Barracks inputs require the explicit continuous-mode flag described below. Gold Levy has verified normal and doubled receipts. Automatic refill and return speedups still need live acceptance. Legacy outfit jobs retain their requested quantities in the plan. Continuous mode holds those commanders until exact outfit verification is supported.

**Action status** in Activity and `--status` uses the runner's effective plan. It shows each configured action, the availability of its live adapter, and the reason it is blocked or waiting. An inspection due still requires a current game observation and policy check. Earlier receipts and scheduled retries appear separately.

The supervised surveys use the regular runner lock and require `RTW_SWEEPER_OBSERVER=1`, a separate unpaused `--plan-file`, and `--maintenance-home OWNER X Y`. `--survey-refill COMMANDER` opens the named Outfit view and prints partial reserve counts, the command gauge, and applicable verified Test 5 unit costs. `--survey-levy` locates the city’s Gold Levy entry without tapping it. If the Gold Levy panel is already open and recognized, the survey prints its scoped screen text for review. `--survey-recall COMMANDER` focuses at most one matching shortcut and reports the exact returning commander, route and countdown. Its survey plan must use the same session ID as the recorded sweep. Add `--recall-offer` to also open and read the native Recall Speed+ sheet and return to the world map. This survey never selects Use or Finish NOW. An unpriced Finish NOW label is reported with `gem_cost: null`.

`--survey-heal` captures the Apothecary's Select All draft and scrolls the roster. It prints the separate occupancy and selection gauges, the grain and timer quotes, and the verified named rows before returning to the map. It leaves treatment submission to the normal healing workflow.

Add `--survey-refill-stock TROOP` to verify the named reserve on its Barracks card after the runner visits Outfit. This prints Barracks stock and any existing training count separately from the Outfit reserve and field text. Start outside Outfit for the combined route. An already-open Outfit is read in place to preserve any draft. The game’s Auto prompt is reported as an unavailable exact draft because it gives no named quantities. Use `--inspect-maintenance` with the manual quantity control already open to capture its visible text without inputs. The remaining evidence is a manual Outfit view that shows the troop name and exact quantity before saving, followed by matching named Army and Barracks counts.

`--return-to-map` verifies the world map or leaves the exact Conscript exit prompt for an unsubmitted draft, then stops. It uses the same supervised requirements and refuses to proceed while a march submission or maintenance receipt is unresolved.

`--recover-expired-dispatch` uses the same supervised requirements, a pinned `--expect-revision`, and the original session ID. After the estimated round trip and a 30-second buffer, it checks for the exact commander's Outfit at the recorded settlement and returns to the map. Successful recovery keeps the old outcome and losses unknown, preserves reserved stamina, and blocks replay of the unresolved target. During continuous sweeping, RTA can continue with a different commander and target once the sweep surface is verified. It keeps the unresolved reservation in the journal and excludes it from confirmed march and concurrency counts.

Observed runs keep local replay bundles in `.tmp/decision-evidence`. Each ZIP contains lossless native frames and a `manifest.json` with the capture IDs, linked inputs, build, plan revision, and recognized fields behind the decision. Refused healing, refused training, refused dispatches and submitted actions have separate slots. The latest bundle replaces the previous one in its slot, with a 24 MiB limit per bundle. `decision_evidence` in the report shows missing frames and writer failures. Keep these bundles private because native frames can contain account information.

Outfit stock pairing and march return checks record the examined regions and the first unmet check on each relevant frame. The archive worker projects those regions from recognition pixels into a `marked-*.jpg` preview using the viewport listed in the manifest. It keeps up to two distinct marked previews per refusal bundle alongside the original native images. A draw stays scheduled for the next round and its badge evidence is retained under `return-refused.zip`.

## Headless commands

Run these from the sweeper folder. None opens the settings window.

```bat
check.bat
RTA-headless.bat --dry-run
RTA-headless.bat --once
RTA-headless.bat
RTA-headless.bat --status
RTA-headless.bat --watch-status
RTA-headless.bat --inspect-maintenance
RTA-headless.bat --inspect-battle
```

- Copy `plan.example.json` to `plan.json` for a small manual roster. `plan.expanded.example.json` is a paused example with hybrid selection, session caps, and maintenance configuration. The launcher can create the plan without editing JSON.
- **Dry run** in the launcher checks the current forms or JSON draft without saving. Headless `--dry-run` prints the exact validated plan and its revision. Include the same `--plan-file` and `--local-home` arguments as the future start to check that plan. Use `--config-file` with dry run to validate a separate connection settings file. `--check` through `RTA-headless.bat` or `check.bat` is a separate read-only screen check.
- Activity shows the plan file reported by the runner. Launcher Pause and Resume edit the saved `plan.json`; a headless run started with a separate plan uses that file's pause setting.
- `--once` ignores legacy scan and outfit jobs. It skips an unknown or unsafe target. If an earlier dispatch is unresolved, it works on that dispatch first. An exit code of 0 means the run reached its verified completion condition. A timeout, a missing plan, or an unqualified condition can produce a nonzero exit.
- `RTA-headless.bat` loops continuously under the saved plan. Press Ctrl+C in its console to stop. A headless plan can be paused and resumed by atomically saving `paused` to `true` or `false`. Invalid edits pause input and show a diagnostic.
- `--status` and `--watch-status` read the local report. `--inspect-maintenance` and `--inspect-battle` read an already open game panel without tapping. For casualties, open **Total → Overview** in the game. For owned treatment items, open **Apothecary → Speed+** during a treatment. Conscript inspection lists running and idle queue positions separately. Continuous CLI starts can explicitly enable the legacy `commands.json` coordinate interface with `--allow-commands`. Normal runs and `--once` leave that interface off. Direct coordinates require verification of the intended screen.
- Outside Windows, running `python sweeper.py --dry-run` or using the other Python flags may work in a compatible ADB environment, but this distribution and launcher were tested on Windows.

## Choose a roster and define risk

| Choice | Configuration |
| --- | --- |
| Manual | Use `selection.include` with `auto_fill: false`, or list named `sweep` rules in a legacy plan |
| Automatic | Set `include: []` and `auto_fill: true`. Set `session_id`, a number or `null` for `max_total_commanders`, and the safety evidence requirements |
| Hybrid | Name required commanders in `include` and set `auto_fill: true`. Named commanders reserve slots even when unavailable |
| Excluded | Use `exclude`. A name explicitly included and excluded makes the plan invalid |

In **Commanders → Commander selection**, enter a positive whole number or choose **Unlimited** for **Total commanders per session** or **Simultaneous marches**. Unlimited saves as JSON `null` for `selection.max_total_commanders` or `selection.max_concurrent`. **Default** omits the field. An omitted `max_concurrent` keeps the one-march default. Automatic fill requires a session ID and an explicit total limit or Unlimited. RTA verifies eligibility for each dispatch and confirms its identity before sharing the session with another march.

In this example, two slots belong to named commanders and up to three eligible commanders can fill the other slots. Accepted entry labels reflect the game language.

```json
{
  "session_id": "my-season-session",
  "selection": {
    "include": ["Commander A", "Commander B"],
    "exclude": ["Commander C"],
    "auto_fill": true,
    "max_total_commanders": 5,
    "max_concurrent": 1,
    "auto": {"min_level": 25, "max_level": 40, "min_stamina": 30, "min_power": 60000}
  },
  "safety": {
    "allowed_difficulties": ["Evenly matched"],
    "min_verified_battles": 5,
    "min_supported_win_percent": 60,
    "max_losses_per_battle": 80,
    "max_session_losses": 280
  },
  "caps": {"max_stamina": null, "max_runtime_minutes": null}
}
```

In **Commanders → Per-commander sweep rules**, edit a named commander to set target levels and encounter difficulty. In JSON put the settings in that commander's `sweep` entry.

```json
{"commander": "Isildur", "min_level": 40, "max_level": 40, "min_troops": 6000, "difficulty_mode": "Evenly matched or easier"}
```

Set the global range with `safety.min_mob_level` and `safety.max_mob_level`. A commander inherits either bound left blank. Set both to the same number for an exact level. Native Search can return targets at or below its setting. RTA verifies the actual target level against the selected commander's range before sending.

**Combat policy** can use a native difficulty threshold or **Unrestricted**. A blank commander policy inherits `safety.difficulty_mode`. The supported threshold labels are **Evenly matched**, **Overwhelming**, and **Terrifying** in increasing order. A threshold requires readable evidence of an applicable label. Unrestricted permits an unknown or disputed difficulty. These modes skip the legacy defender-power ceiling and army-to-defender ratio. RTA still checks commander identity, troops, stamina, travel time, the exact target, and any separately configured loss and resource limits. Existing plans can keep their legacy label and power settings.

Session duration and stamina have no limit by default. Use **Unlimited**, omit the fields, or set them to `null`. Each commander still needs enough current stamina for the selected order. Reusing a `session_id` carries confirmed receipts and reserved stamina across restarts. An optional numeric session limit accounts for unresolved orders too. An order that is still fighting keeps its target reserved until a fresh observation confirms the return or the order is otherwise reconciled.

Optional `scoring` ranks classes of targets using verified reward amounts, observed time and stamina, and any configured resource and loss weights. A high weight on Mathom coins, gems, or commander XP prioritizes that resource when there is sufficient evidence. Missing amounts and costs make a sample ineligible when its field is required. A new account may have no eligible history for automatic or scored selection. A manual roster under conservative difficulty and stamina settings can build that history. Live samples verified Commander EXP, Fellowship EXP, gems, stone, and grain. Saved report replays also verified wood, ore, and gold. Ring EXP, Mathom coins, and other reward fields remain unknown when there is no verified amount.

Use `python reward_replay.py --journal dispatch-copy.json report.png` to preview reward evidence from a saved Battle Report. The replay matches the commander, location, defender level, exact battle timestamp and outcome to one journal receipt. It prints newly attributable amounts and the capture SHA-256. Repeating a capture in the same preview credits each amount once. The command reads the supplied files and prints its result.

Use `python reward_replay.py --inspect-items report.png` to identify a labelled item on a saved report without a journal. A verified Mathom Medal tooltip and matching icon produce one item observation with an unreadable quantity. The observation carries its capture SHA-256 and adds no currency or EXP to a receipt. Repeated copies of the same capture appear once. An open item tooltip can cover the attacker's name, so the receipt preview requires a clear report for numeric attribution.

## Troops, training, and healing

The native Auto refill uses the smaller Army button above **Outfit**. In a session it can replenish an existing in-town formation when matching reserves are observed. It accepts a verified partial gain and records the actual troop count increase. Set `refill.enabled` to `false` to disable it. A specified troop mix or legacy Outfit job requires the exact Outfit path. If the reserve floors or a session cap cannot be protected, the runner leaves that army alone and continues with other eligible commanders.

In **Troops → Army composition**, select a commander to preview, then use **Exact target counts** or **Percentage mix**. The troop dropdown comes from observations. Stock is shown before and after the configured per-type reserve. The shared preview also applies eligibility, command costs, pooled reserves and, for the percentage mix, the remaining session refill limit. **Read open Outfit screen** can read a visible command gauge and some reserve counts. A partial or stale observation can leave command costs and the projected mix unknown.

**Troop headcount** is the default percentage basis. **Command capacity** uses each type's share of weighted command instead. Enter positive percentages that total 100%, with up to two decimal places. A percentage mix and exact counts or automatic fill are separate choices. Use **Commander troop overrides** to inherit the default mix, replace it, or disable it for one commander. The launcher and headless runner share the same plan fields and validator. [JSON examples](REQUIREMENTS.md#examples-and-local-commands).

Troop policy supports manual allocation with `manual`, automatic fill with `auto_fill`, and hybrid use of both. Required `include` types and prohibited `exclude` types apply before filling. `reserves` applies per troop type and `global_reserve` protects the total pool. A `troops.commanders` entry inherits required and excluded types and can increase reserve floors. Exact allocations outside verified capacity or stock are rejected. See [configuration examples](REQUIREMENTS.md#examples-and-local-commands).

Refill uses the same planner with verified current composition and stock and a per-session unit cap. Named and automatically selected commanders use the same rules. An automatic candidate must pass the dispatch checks to reserve a slot for refill. The apothecary planner requires known occupancy above its threshold, known costs, reserves, and spend caps. Owned speedups are optional and capped, with an inventory floor. The barracks planner uses designated queues and prioritised troop types, protects units and resources, and caps total training and resource spend. Each verified timer schedules a fresh observation of that queue. A new batch requires a fresh free-queue observation.

Commander and march caps are optional. An unresolved Send retains its commander and target reservations so other eligible armies can proceed. Live trials verified overlapping marches, accepted Select All treatments, and normal and doubled Gold Levy claims. Automatic training, refill and return-speedup receipts are still pending. See [verification status](REQUIREMENTS.md).

### Supervised maintenance qualification

After live operation is explicitly resumed, use `RTA-headless.bat --live-maintenance` for the first supervised check. It uses the same runner lock, plan, and receipt file as the regular script. Validate with `RTA-headless.bat --dry-run` first. For a maintenance-only qualification, use a plan containing a unique `session_id` and the one maintenance policy being tested, with explicit caps. Leave the sweep roster, automatic commander selection, legacy commands and outfit jobs out of that plan. The standard launcher start remains available for regular sweeping.

With `RTW_SWEEPER_OBSERVER=1`, `RTA-headless.bat --heal-once --plan-file path\to\healing.json` runs one Apothecary visit under the existing runner lock. The healing plan needs a session ID, an enabled Apothecary policy and explicit resource limits. If the full selection exceeds the grain available after reserves and the session cap, the runner adjusts selected quantities and reads the game's updated grain quote before submitting an affordable draft. Any wounded troops left over can be treated when the queue is free and funds are available. A submitted treatment must match the recorded receipt before another treatment can begin. If the world map opens on your settlement without an Enter button, add `--heal-home OWNER X Y` so the script can identify the settlement and verify its coordinates before entering.

For one supervised Barracks visit, set the same observer variable and run `RTA-headless.bat --train-once --plan-file path\to\training.json --maintenance-home OWNER X Y`. Use a separate training-only plan with a session ID, one designated queue, a useful troop type, a batch size and explicit spending limits. The command exits with 0 after a verified training submission, 3 when it submits nothing, or 1 on a blocked or uncertain run. The receipt records a started queue and its timer. The troops become available when the queue completes.

The maintenance status lists requested actions without a qualified adapter in `unsupported_kinds`. Available maintenance can still run. Sweeps that require verified troop composition wait for the refill adapter.

- **Apothecary**. Set `apothecary.threshold_percent` to `0` to treat whenever there are wounds. With empty troop restrictions the adapter uses **Select all** and checks the exact game quote and enabled **Treat** button. An affordable full selection needs no roster scrolling. Set `apothecary.include` or `apothecary.exclude` to restrict which troop types are treated. An active treatment uses its countdown. A displayed zero can still represent an active treatment. An empty queue with no wounds schedules a later check.
- **Treatment Speed+**. Owned items require a separate enable switch, an item reserve and a session limit. The first qualification uses an item that leaves a readable countdown. The receipt pairs the timer reduction with one exact inventory decrement.
- **Barracks**. Use an explicit quantity for each desired troop, a priority list if needed, and the position IDs `upper_left`, `upper_right`, `lower_left`, or `lower_right`. Guardian is the first troop with a verified draft portrait, and `Guardians` also matches its card. The first eligible idle position chosen by the game must be designated. Before submitting, the runner verifies the queue portrait, exact batch size and itemized resource cost, including a zero-gold quote. Additional troop portraits and live roster-driven demand still need verification.
- **Receipts**. The runner saves an intent before applying a treatment, training batch, or item. It counts a job when the exact active treatment or training queue confirms it. A receipt can record the exact accepted quote while the wallet display remains rounded. The report counts confirmed treatments with unavailable headcounts separately from verified troop totals. An unreadable receipt stays pending for later reconciliation without a second submit.

### Gold Levy

Gold Levy has its own settings tab and JSON policy. Set `levy.enabled` to request automatic claims. Gem doubling is off by default. Enable `double_with_gems` to prefer a doubled offer when it fits the wallet and any configured limits. Use `claim_sequence` for an ordered list of free or double claims. Only verified receipts advance the list, including across restarts of the same session. Enable `require_double` to require a doubled offer after that list is complete. A required doubled claim waits when the paid offer is unavailable or unaffordable. Claim and gem caps are optional. Claims, gold, and gems spent appear separately from sweep rewards.

The game shows remaining attempts, gold per levy, the gem cost of Double Levy, and a timer for the next attempt. RTA reads these controls from the native screen. A claim requires one fewer available attempt, the exact expected gem change, and a matching gold quote. A supervised run verified two normal claims at 17,200 gold each and three doubled claims at 34,400 gold and 100 gems each. RTA scheduled the next check from the native cooldown. Gold totals use the accepted native quotes because the wallet abbreviates and animates its balance.

### Return march speedups

The Commanders tab and JSON plan expose the optional Return march speedups settings. They are off by default. Set a minimum remaining return time, a maximum item duration, an ordered list of exact owned item names, a reserve per item type, and a total item limit for the session. A commander override can disable speedups, restrict or reorder the allowed items, and tighten the threshold or reserve. Enabled plans need a session ID. The runner skips the option with a clear status when the live adapter is unavailable.

Return settings accept separate `max_items_per_session` and `max_gems_per_session` limits. A blank or `null` limit is unlimited. `gems_enabled` defaults to false, and `instant` starts eligibility as soon as a return is verified. The live adapter can submit the verified dedicated Recall Speed+ item for a tracked returning march. It records the intent before using the item and looks for a matching inventory and timer change. Native gem and universal item offers remain unavailable. The offer and any unresolved receipt are retained under `.tmp/decision-evidence/recall-survey.zip`.

Per-commander sweep rules support `mob_include` and `mob_exclude`. An empty include list allows all unexcluded mobs. Exclusions take priority. Use `safety.target_commanders` to restrict a mob type to named commanders even when new commanders join the automatic roster. For example, `"target_commanders": {"Mumakil": {"commanders": ["Aragorn II, King of Men"]}}` reserves Mûmakil targets for the King and leaves his other targets available.

## Reports, recovery, and performance

Run the passive collector beside an observed session to retain orders and receipts across runner restarts. Set the reporting start to the intended window and reuse the same ledger when the runner restarts.

```powershell
.venv\Scripts\python.exe overnight_telemetry.py record --source . --ledger .tmp\overnight.sqlite3 --start 2027-01-02T04:27:00-06:00 --publish .tmp\overnight-summary.json --follow
```

The launcher and `--status` read the published summary. Set `RTA_OVERNIGHT_REPORT` when the publication is outside the checkout. The collector reads existing runner files and separates verified battle rewards, unknown values, maintenance spending, and pre-window battles.

For a monitored run, set `RTW_SWEEPER_OBSERVER=1` to publish a bounded feed of existing captures under `.tmp/observer-feed`. The read-only observer pairs a guarded input with its latest verified pre-input frame and the first capture after that input when both frames are available. It records verified progress from matched marches and receipts. Each run numbers its feed records. If coverage breaks, the runner stops with `stopped: observer evidence incomplete`. The observer reports the gap and any affected input and frame IDs, and any pending action stays in its journal for reconciliation. Frames and input timings stay local. Set `RTW_SWEEPER_INPUT_TRACE` to `.tmp/live-inputs.jsonl` or an absolute local path for the optional rolling gesture log, which retains the current file and one previous 256 KB file.

An observer gap stops the monitored runner. The monitor marks the incomplete sequence and leaves the current input and its paired frames empty. It retains the preceding input as historical evidence. The runner also writes the gap to `report.json` so it is visible if the observer log cannot be written. A game action that might already have been submitted stays pending in its journal for reconciliation on restart.

- The sweeper starts with the game’s current search and advances through its displayed result count before trying another location. Manual directional swipes are off by default. Set `search_rings` above zero only if you want directional fallback after current-location and native return-to-city searches. It waits for the centered search marker before opening a result. If the card fails to open, it can restore and retry that exact result once. Opening a card can change the game’s search starting point. When that happens, the sweeper reads the new scope in place and skips already verified coordinates. It skips occupied or already tried targets and leaves a search when the result count changes, a candidate repeats, or the scope is exhausted. An unreadable result is recorded separately from a verified empty search.
- The scheduler limits time spent searching, selecting an army, reading a report, or checking maintenance. After a timeout it only navigates back from a recognized screen. The report records the phase, time spent, and due work. An unresolved action stays in its journal. A second stall in the same phase without verified progress stops the runner.
- Mob Search returns targets at or below its selected level. Set the minimum and maximum levels for your server in the plan. The runner checks the actual level on each mob card. After a verified empty result, it skips equal and lower bounds at the same starting point until the retry window expires.
- Before a fresh sweep session searches for mobs, the runner verifies the settlement's search starting point. After a relocation it discards old search and travel observations and keeps the dispatch journal.

- `report.json` shows current status, mode, per-commander reasons, and verified outcomes. Reward and casualty entries show a known subtotal and the number of unreadable receipts. The runner can read the allied wounded and dead from a chart whose commander and enemy level agree with the matched report. The combined count measures troops removed from that army. Zero is meaningful only when the underlying field was observed or no receipts exist. Earlier receipts can still count toward comparable history. Any casualty fields they lack stay unknown.
- `dispatch.json` carries the unresolved dispatch, verified battles, and session totals. Keep it when updating. If a report is missing, the runner blocks another dispatch before retrying the uncertain action. Inspect the existing march and report history before resolving a journal manually. Deleting the journal can remove protection against a repeat.
- `maintenance_receipts.json` holds scheduled checks, a pending action, verified receipts, and session spending totals when a qualified adapter supplies them. Keep the file with the runner. The Activity tab reports submitted training and treatment separately from completed sweeps. The Activity tab and `--status` both show scheduled maintenance checks. Observe an exact pending job in-game before resolving any uncertainty. Live maintenance still requires the corresponding game adapter.
- `search_cache.json` contains expiring local search and travel observations scoped to a session and emulator. `latest.jpg` and `stuck.jpg` are local debugging frames. Keep them and active settings out of shared commits.
- Live status also records completed sweeps per elapsed session minute and counts the captures and OCR calls used to prepare each submitted order. These capture and OCR counts start at the mob card and end at submission.
- The target is 50 ms for script-controlled work. Inter-input time includes capture, OCR, emulator work, and game readiness. In a six-sample read-only 4K map comparison, raw capture transport took 0.92 seconds p50, gzip-compressed raw took 1.01 seconds, and PNG took 3.14 seconds. Raw capture through a recognized map decision took 2.04 seconds p50 and 2.20 seconds p95. 1080p OCR read the same report identity and gem amount. `capture_mode: "raw"` is optional and falls back to PNG if the emulator layout is unsupported. `ocr_width: 1920` limits OCR input size while preserving Android tap coordinates.
- To measure your own live connection, open the world map or an existing battle report and run `.venv\Scripts\python.exe benchmark_capture.py --screen map --samples 15`. Use `--screen reports` for an open battle summary. Add `--format raw` or `--format png` to compare captures without editing your settings. Add `--full-scene-ocr` to compare with full OCR for scene checks. The tool reports capture transport, decoding, resizing, recognition, and total capture-to-decision timing after setup. It makes no taps and saves no frames. After an input, the runner requires a fresh capture. It reuses text only for a byte-for-byte match in the same screen region.
- A failed capture invalidates the previous frame for verified inputs. Outbound confirmation can reuse one recent post-dispatch frame, with commander, destination and timer all checked together. Readiness polling checks the deadline and plan before starting another capture. The snapshot scoping and deadline patterns were informed by the open-source FGA project. [FGA reference revision](https://github.com/Fate-Grand-Automata/FGA/tree/653df9378302273c1d4eaffc65ac4d8a1001e97c/libautomata/src/main/java/io/github/lib_automata)
- The sweeper defaults to shared sweep-preview OCR. A supervised comparison matched every checked field on five live previews and reduced median recognition from 1.75 to 1.05 seconds. For comparison, clear **Faster sweep preview recognition** under Connection or set `shared_order_ocr` to `false` in `config.json`. Run `.venv\Scripts\python.exe benchmark_capture.py --compare-order-ocr --image PATH --samples 7 --ocr-threads 2` to compare readers on a saved Choose Army screen with an exact selected commander and Sweep preview. The benchmark checks target, commander, cost, travel time, power, and difficulty before reporting timings and OCR call counts.
- On the known 1080p Sweep preview layout, the runner can read coordinates, combat level, defender power, stamina, travel time, and difficulty from fixed regions after matching the selected commander. Before Send, the full reader verifies the same current frame and stops if the readings disagree.
- The experimental `--once --jpeg-first-order` qualification uses one native JPEG immediately after a verified commander-row tap. It requires the primary runner checkout, its existing lock, the pinned raw connection, and `RTW_SWEEPER_OBSERVER=1`. Run it only in an approved supervised trial. Screens outside this selection step keep the default capture mode. A still-forming or unreadable quote can trigger one fresh raw read from the same device, display and input generation. A visible commander or target conflict stops the attempt. Both sources must pass all applicable checks on one current frame before Send. An order frame in this mode expires 1.5 seconds after receipt.
- Under normal sweeping the runner opens reports only after it observes a journaled commander returning along the exact target-to-settlement route and an increase from the badge count saved for that dispatch. A timer schedules an observation without interrupting a valid search. After an exhausted search, these observations continue independently of the search retry delay. An unreadable or unmatched report leaves the receipt unresolved after one attempt. In a new local session, a fresh sendable quote from the same settlement can requalify a commander after the full prior outbound and return window has elapsed. The prior battle stays in its original session with unknown outcome and losses.
- For a supervised recovery of missing casualty counts, use `--recover-casualties X,Y@UTC_EPOCH` with one or two distinct journal identities, `RTW_SWEEPER_OBSERVER=1`, and a separate unpaused `--plan-file`. The primary runner lock must be available, with no unresolved march or maintenance action. This mode navigates the Notification list and verifies up to six visible pages per receipt. It fills casualties only after the report matches and the chart provides exact wounded and dead counts. A missing or ambiguous report stays unresolved. The mode exits without sweeping, healing or changing the normal plan.
- Choose Army uses the visible card header and stats to locate the tap. The roster must settle after a swipe, and Send still requires the intended commander highlighted in a fresh preview. A verified mob search panel can reuse its current frame to continue the native result sequence. In offline replay on three captured search panels, the targeted read took 0.22 seconds median versus 0.58 seconds median for generic screen recognition followed by panel OCR. This timing excludes emulator capture and game transitions.
- The first frame after army selection is checked for the difficulty banner. The reader can recover exact text from a faint banner using contrast adjustment on that same frame. The commander, target coordinates, combat level, difficulty, power, stamina cost, and travel time must agree on the frame used for Send. A forming quote may receive one fresh read when the commander and target already match. A complete quote with an unreadable banner is skipped.
- After a preview, the runner resumes the next native search result within the same level and starting point. If reopening Search changes that starting point, the runner reports both origins and the number of results left unexamined.
- Fixed-line OCR verifies the exact Choose Army and Sweep headings when both are readable in their usual positions. On 12 replay passes over three saved order frames, the median heading read fell from 140 ms to 14 ms. The general reader still handles unclear headings and other screens. This benchmark measures heading recognition only.
- At startup the sweeper checks for an owned settlement card or a recognizable Castle shortcut. If home coordinates are already known, it can open native mob search from a world map with a selected land tile or mob. It verifies the displayed Starting point before treating the search as a home search. An unfamiliar map, uncertain selection, or different origin stops that attempt with a specific reason.
- For an observed local run, set `RTW_SWEEPER_OBSERVER=1` and use `start.bat --plan-file PATH --local-home OWNER X Y`. The optional `local_search_radius` plan field bounds the native search origin in map units around that settlement. The default `0` requires the starting point to match home. The runner verifies the displayed level and origin and keeps each result sequence bound to its native scope. Resuming with an active order requires matching its emulator, session ID and saved home coordinates.
- The runner defaults to four OCR worker threads. An offline replay matched the order preview, battle report, and treatment observations on all 18 reads per setting. Compared with automatic thread selection, four threads reduced p50 recognition from 1.27 to 1.13 seconds and p95 from 1.99 to 1.30 seconds on the test computer. This excludes emulator capture. Tune the count under Connection or set `ocr_threads` to `0` in `config.json` for automatic thread selection.
- To compare the experimental fast report reader, run `.venv\Scripts\python.exe benchmark_capture.py --compare-report-ocr --image PATH --samples 7 --ocr-threads 2` on a saved victory, defeat, or draw summary. Omit `--image` to measure a live report from an idle runner checkpoint. The benchmark verifies the timestamp, target, commander, defender level, recognized rewards and losses before reporting the timings. The active runner's report reader stays on its existing setting during qualification.
- To compare raw capture through the ADB executable and directly through its existing local server, leave a map or completed report open and run `.venv\Scripts\python.exe benchmark_capture.py --compare-raw-transport --screen map --samples 7 --ocr-threads 2` with the runner stopped. This comparison requires an explicit loopback `adb_serial` and `adb_server_port` in the existing configuration. It checks frame layout and recognition, makes no taps, and reports transport, decode, and capture-to-decision timings. The direct connection also measures device selection, time from the capture request to the raw frame header, payload transfer, and the wait for the stream to end. The header time includes the guest capture and any buffering before the header arrives. This experimental transport is used only by the benchmark.
- The experimental Windows Graphics Capture checkpoint targets one explicitly pinned BlueStacks window. Build the helper from this checkout with `./native/build_window_capture.ps1` using Microsoft Visual Studio Build Tools with the C++ workload and Windows SDK. The helper is built into the checkout’s ignored `.tmp/window-capture` directory. Its `--capabilities` query checks the Windows API and window interop without opening a capture session.

  Run the checkpoint from RTW1's primary checkout with the sweeper stopped and a stable world map or Mobs search already open:

  ```powershell
  .venv\Scripts\python.exe sweeper.py --window-runner-root "D:\path\to\RTW1\mob-sweeper" --window-capture-checkpoint HWND PID "C:\path\to\BlueStacks.exe" WINDOW_W WINDOW_H X Y W H
  ```

  Pin RTW1's actual absolute runner directory. The checkpoint opens its existing runner lock before reading its actual raw configuration. It exits from linked worktrees, when another runner owns the lock, or when the connection settings or connected device differ from the pinned source. Supply the known top-level game window handle, its process ID and executable path, the capture item's exact pixel width and height, and the guest viewport rectangle in those pixels. The rectangle excludes window chrome, toolbars, and borders. It must preserve the guest aspect ratio to normal whole-pixel rounding. An incorrect window size reports the actual capture-item dimensions and exits before starting capture. The current raw loopback connection supplies an authoritative screenshot before and after the sample. Start only as an opted-in capture session since Windows can show its normal capture border. The probe leaves focus, window position, and game state alone.

  The probe keeps up to 20 fresh samples with a 10-second native acquisition budget and requires exact screen and search/selection agreement plus visual similarity to the raw references. `.tmp/window-capture-checkpoint.json` records per-frame compositor timestamps, readiness and readback timings, the input generation, and observed foreground and possible occlusion. Occlusion is estimated from overlapping visible window bounds. A minimized, hidden, resized, or stale window blocks qualification. For a background result, the pinned window must already be out of the foreground, and proving visible guest updates also requires pixels to change during the sample. The production runner continues using raw capture.

  In a read-only background Mobs check, two compositor frames matched the raw search panel. Each arrived 5–7 ms after rendering, with 2.23 seconds between fresh frames. The probe rejected 321 stale frames. This measures copy latency and idle frame delivery. It does not establish how quickly a fresh Army Order preview appears after a selection.
- For an optional read-only video benchmark, install PyAV in the local environment and run `.venv\Scripts\python.exe benchmark_capture.py --compare-stream --screen map --samples 15 --ocr-threads 2` with the runner stopped. The tool compares 720p Android video with one stable screenshot on the default display. It reports startup, decoded-frame intervals, and stable-scene recognition. Freshness after inputs still needs qualification before video can drive any game action.
- To monitor an existing runner without connecting to Android, run `.venv\Scripts\python.exe observe_runner.py RUNNER_DIRECTORY EVIDENCE_DIRECTORY --seconds 600`. Choose a local evidence directory outside the runner checkout. The observer reads status, receipts, input timing, and existing game frames. It retains at most 24 thumbnails. ADB input success records transport. A matched receipt verifies the game action.
- `python -m unittest` runs the local suite. `python benchmark_replay.py` reports local decision-ready, inter-input, and whole-replay timing. The virtual replay excludes ADB, OCR, network waits, and animation.

If the screen check cannot connect, verify the exact loopback serial, bundled executable, and ADB server port. Confirm that the Android instance is running with the setting saved. If map recognition fails, close overlays and open the English world map. If a plan is invalid, the launcher highlights the first conflict and saves no new valid configuration until corrected. If the process reports an unknown screen or pending dispatch, inspect the Activity tab and verify the exact in-game state. Avoid retrying the operation manually until you know whether it already occurred.
