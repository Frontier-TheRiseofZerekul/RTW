# Mob Sweeper

Sweeps mobs for XP and resources in LOTR: Rise to War clients running in an Android emulator on Windows. Works with BlueStacks, LDPlayer, MuMu, Nox, MEmu and other emulators that support ADB. Your mouse and keyboard stay free.

**The script only carries out actions.** Which commanders sweep, which mobs they take and how their armies are outfitted all come from `plan.json`. Claude writes that file after looking at the script's report, or you can write it by hand. With no plan, the script does nothing.

> **Check your server's rules first.** Some servers ban automated play. You use this at your own risk.

## Setup

1. Get the files: `git clone -b scripts https://github.com/Frontier-TheRiseofZerekul/RTW.git`, then open the `mob-sweeper` folder. Or switch to the `scripts` branch on GitHub and use **Code > Download ZIP**.
2. Set up your emulator:
   - Turn on ADB. In BlueStacks it is **Settings > Advanced > Android Debug Bridge**. In others, look for ADB debugging in the settings.
   - Use a landscape 16:9 resolution, such as 1920x1080 or 1600x900.
   - Set the game to **English**.
3. Run `install.bat`. You do not need Python: if no compatible version is found, it downloads one into this folder. Packages and temporary files stay here too.
4. Open the game on the world map and run `check.bat`. It taps nothing and should say the map was recognised.
5. Run `start.bat`. Press Ctrl+C in its window to stop.

Do not play in the same emulator window while it runs, because it taps in the same game.

To update a copy made with `git clone`, run `update.bat`. Your settings and plan are kept, and a running sweeper restarts itself.

## The plan

Copy `plan.example.json` to `plan.json` and edit it, or have Claude write it. Changes are picked up while the script runs.

| Field | Meaning |
|---|---|
| `plan_id` | Any text. **Change it whenever you want `scan` or `outfit` done again** |
| `paused` | `true` stops all actions |
| `scan` | Look over every army and the reserves once, and put them in `report.json` |
| `outfit` | Unit counts per commander, done once per `plan_id` before sweeping |
| `sweep` | Who may sweep. Nobody else is ever sent |

Each `sweep` entry needs a `commander`. The rest is optional:

| Field | Meaning |
|---|---|
| `min_level`, `max_level` | Range of mob levels |
| `min_stamina` | Rest below this stamina |
| `min_power` | Rest when the army's power falls below this |
| `max_march_minutes` | Longest march, using the time shown in game |
| `avoid` | Mob types to skip, e.g. `["Mumakil"]` |

Outfitting changes the counts of units that are already in the army. It saves only if every count comes out right; otherwise it changes nothing and says why in the report. The commander has to be in the city.

## What the script does by itself

- Finds the highest-level mobs the plan allows, near your city and your stationed armies.
- Sends whichever planned army is free and has the shortest march, after checking that the right one is highlighted.
- Lines up the next mob while armies are out, so the first one back leaves again quickly.

It never spends gems, uses items or allocates points.

## Files it writes

- `report.json`: stamina, army power, sweeps, defeats and draws, the last scan and recent activity.
- `latest.jpg`: the last screen it looked at. `stuck.jpg`: a screen it did not know.

## Using it with Claude

Give Claude access to this folder and ask it to manage the sweeper. Claude reads `report.json`, decides who sweeps and how they are outfitted, and writes `plan.json`.

For anything the script has no step for, such as adding a new unit type to an army, Claude can write one-off taps to `commands.json` and read `results.json`:

```json
{"id": "a1", "stay": true, "actions": [{"shot": "now"}, {"tap": [640, 360]}, {"wait": 2}, {"read": true}]}
```

Positions are on a 1280x720 picture. Use a new `id` each time. With `stay`, sweeping waits up to 5 minutes for the next commands.

## Settings

`config.json` only covers connecting and searching.

| Setting | Meaning |
|---|---|
| `search_from_stationed_armies` | Also search around armies stationed outside the city |
| `search_rings` | How far to look around the city, 0 to 3 |
| `spots_to_compare` | Spots to check for higher-level mobs before settling. Lower means less waiting |
| `empty_spot_retry_minutes` | Wait before searching an empty area again |
| `report_check_minutes` | How often to read battle reports |
| `lag_seconds` | Extra wait after each tap on a slow connection |
| `adb_serial` | Which emulator to use when several are open, e.g. `127.0.0.1:5555` |
| `adb_path`, `display_id` | Only if the emulator is not found |
| `package` | Only if the game's Android package name does not contain "lotr" |
