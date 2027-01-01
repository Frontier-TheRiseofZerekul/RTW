# Mob Sweeper

Sweeps mobs for XP and resources in LOTR: Rise to War clients running in MuMu Player on Windows. It works with any faction, mob level or commanders, because it reads what is on screen instead of using a fixed list.

It controls the emulator through ADB, so your mouse and keyboard stay free.

> **Check your server's rules first.** Some servers ban automated play. You use this at your own risk.

## Setup

1. Get the files: `git clone -b scripts https://github.com/Frontier-TheRiseofZerekul/RTW.git`, then open the `mob-sweeper` folder. Or switch to the `scripts` branch on GitHub and use **Code > Download ZIP**.
2. You do not need to install Python. If you have no compatible version (3.10 to 3.14), `install.bat` downloads one from python.org. Python, packages and temporary files all stay in this folder, so nothing large goes on your C drive.
3. Turn on ADB in MuMu Player's settings. Set the game to **English** and a 16:9 resolution.
4. Run `install.bat`.
5. Open the game on the world map and run `check.bat`. It taps nothing and should say the map was recognised.
6. Run `start.bat`. Press Ctrl+C in its window to stop.

To update a copy made with `git clone`, run `update.bat`. Your settings are kept.

## What it does

1. Searches for the highest mob level allowed, from your city, your stationed armies and the area around them.
2. Opens the army list and compares the free commanders who have enough stamina and troops.
3. Sends the one with the shortest march, after checking that the right army is highlighted.
4. Lines up the next mob while armies are out, so the first one back leaves again quickly.
5. Drops a mob level only when nothing higher is in reach.

It reads the battle reports every 10 minutes. After a defeat, that commander gets lower-level mobs.

It never spends gems, uses items, allocates points or changes your armies. It does not refill troops: a commander whose army gets too small is rested and marked "needs more troops" in `status.json`.

## Settings

Edit `config.json`. Changes apply within a minute or so, without a restart.

| Setting | Meaning |
|---|---|
| `paused` | `true` pauses the sweeper |
| `commanders` | Only use these, e.g. `["Kirun", "Witch-king"]`. Empty means everyone |
| `skip_commanders` | Never send these |
| `max_level`, `min_level` | Range of mob levels to attack |
| `commander_max_level` | Cap per commander, e.g. `{"Sunind": 30}` |
| `stop_at_commander_level` | Rest a commander who reaches this level |
| `min_army_power` | Ignore armies below this power |
| `min_power_percent` | Rest a commander whose army falls below this percentage of its best |
| `lower_level_after_defeat` | Lower the mob level for a commander who loses |
| `max_march_minutes` | Prefer marches shorter than this, using the time shown in game |
| `search_from_stationed_armies` | Also search around armies stationed outside the city |
| `search_rings` | How far to look around the city, 0 to 3 |
| `spots_to_compare` | Spots to check for higher-level mobs before settling for the best one found. Lower means less waiting |
| `empty_spot_retry_minutes` | Wait before searching an empty area again |
| `report_check_minutes` | How often to read battle reports |
| `lag_seconds` | Extra wait after each tap on a slow connection |
| `adb_path`, `adb_serial`, `display_id` | Only needed if MuMu is not found |

## If something goes wrong

- `status.json` shows stamina, army power, sweeps per hour and recent activity. `latest.jpg` is the last screen it saw.
- If it stops on a screen it does not know, it saves `stuck.jpg` and waits.
- If `check.bat` cannot find the game, look at `check.jpg` and `check.json`.
