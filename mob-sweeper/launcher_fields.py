"""The form layout for the local sweeper launcher. Validation stays in control.py."""
from policy import DIFFICULTY_MODES, LEGACY_DIFFICULTY_MODE


COMBAT_MODE_CHOICES = (*DIFFICULTY_MODES, LEGACY_DIFFICULTY_MODE)

RULE = {
    "min_level": ("Minimum mob level", "int"),
    "max_level": ("Maximum mob level", "int"),
    "min_stamina": ("Minimum stamina", "int"),
    "min_troops": ("Minimum troops", "int"),
    "min_power": ("Minimum army power", "int"),
    "max_march_minutes": ("Maximum march minutes", "int"),
    "avoid": ("Avoid mob types", "names"),
    "mob_include": ("Included mob types (empty allows all)", "mob_types"),
    "mob_exclude": ("Excluded mob types (exclusions take priority)", "mob_types"),
}
NAMED_RULE = {
    "commander": ("Commander", "commander"),
    **RULE,
    "min_level": ("Minimum target level (blank inherits)", "int"),
    "max_level": ("Maximum target level (blank inherits)", "int"),
    "difficulty_mode": ("Combat policy (blank inherits)", "choice", COMBAT_MODE_CHOICES),
    "allowed_difficulties": ("Legacy allowed labels", "difficulty_override"),
}
TROOP_FIELDS = {
    "include": ("Required troops", "troops"),
    "exclude": ("Excluded troops", "troops"),
    "manual": ("Exact target counts", "troop_amounts"),
    "auto_fill": ("Automatically fill available capacity", "bool"),
    "ratios": ("Percentage mix", "troop_ratios"),
    "ratio_basis": ("Percentage basis", "ratio_basis"),
    "reserves": ("Reserve floors by troop type", "counts"),
    "global_reserve": ("Total reserve floor", "int"),
}
RECALL_FIELDS = {
    "enabled": ("Accelerate returning armies", "bool"),
    "instant": ("Accelerate as soon as a return is verified", "bool"),
    "gems_enabled": ("Allow gems when no eligible owned item can be used", "bool"),
    "min_remaining_seconds": ("Minimum return time (seconds)", "int"),
    "max_item_seconds": ("Maximum item duration (seconds)", "int"),
    "priorities": ("Owned items in priority order", "names"),
    "keep_items": ("Reserve per item type", "int"),
}
PAGES = {
    "Commanders": {
        "": {
            "plan_id": ("Plan name", "text"), "session_id": ("Session ID", "text"),
            "paused": ("Plan paused", "bool"), "scan": ("Scan armies and reserves once", "bool"),
            "local_search_radius": ("Observed local search radius (map units)", "int"),
        },
        "selection": {
            "include": ("Named commanders", "commanders"),
            "exclude": ("Excluded commanders", "commanders"),
            "auto_fill": ("Fill remaining slots automatically", "bool"),
            "max_total_commanders": ("Total commanders per session", "commander_limit"),
            "max_concurrent": ("Simultaneous marches", "commander_limit"),
        },
        "selection.auto": RULE,
        " ": {"sweep": ("Per-commander sweep rules", "rows", NAMED_RULE)},
        "recall_speedups": {
            **RECALL_FIELDS,
            "max_items_per_session": ("Owned items per session", "session_limit"),
            "max_gems_per_session": ("Gems per session", "session_limit"),
            "commanders": ("Commander return overrides", "records", RECALL_FIELDS),
        },
    },
    "Fort bases": {
        "forts": {
            "enabled": ("Enable staging preferences for owned or authorized forts", "bool"),
            "mobs_per_ready_commander": ("Nearby targets per ready commander", "int"),
            "minimum_fort_targets": ("Minimum eligible targets near a fort", "int"),
            "preferred": ("Preferred fort coordinates in X,Y form", "names"),
            "excluded": ("Excluded fort coordinates in X,Y form", "names"),
        },
    },
    "Risk & rewards": {
        "safety": {
            "difficulty_mode": ("Combat policy", "choice", COMBAT_MODE_CHOICES),
            "min_mob_level": ("Default minimum mob level", "int"),
            "max_mob_level": ("Default maximum mob level", "int"),
            "target_commanders": ("Commander restrictions by mob type", "records", {
                "name": ("Mob type or name", "text"), "commanders": ("Allowed commanders", "commanders"),
            }),
            "difficulty_filter_enabled": ("Apply legacy limits when no policy is selected", "bool"),
            "allowed_difficulties": ("Legacy allowed difficulty labels", "difficulty"),
            "min_verified_battles": ("Minimum comparable battles", "int"),
            "min_supported_win_percent": ("Minimum supported win rate (%)", "int"),
            "max_losses_per_battle": ("Maximum troops lost per battle", "int"),
            "max_session_losses": ("Session loss limit", "int"),
            "max_defender_power": ("Maximum defender power", "int"),
            "min_power_percent_of_defender": ("Minimum army power as % of defender", "int"),
        },
        "scoring": {
            "min_verified_battles": ("Minimum comparable reward reports", "int"),
            "reward_weights": ("Reward priorities", "counts"),
            "resource_cost_weights": ("Resource cost weights", "counts"),
            "loss_weight": ("Troop loss weight", "int"),
            "stamina_weight": ("Stamina weight", "int"),
            "minute_weight": ("Time weight", "int"),
        },
        "caps": {
            "max_stamina": ("Optional session stamina budget", "session_limit"),
            "max_runtime_minutes": ("Session duration in minutes", "session_limit"),
            "stop_on_outcomes": ("Stop on these battle outcomes", "outcomes"),
        },
    },
    "Troops": {
        "troops": {
            **TROOP_FIELDS,
            "commanders": ("Commander troop overrides", "records", {
                **TROOP_FIELDS, "ratios": ("Percentage mix", "troop_ratio_override"),
            }),
        },
        "refill": {
            "enabled": ("Request automatic refill", "bool"),
            "reserves": ("Refill stock floors", "counts"),
            "max_units_per_session": ("Session refill limit", "int"),
        },
        " ": {"outfit": ("Legacy explicit outfit jobs", "rows", {
            "commander": ("Commander", "commander"), "units": ("Unit counts", "counts")})},
    },
    "Apothecary": {
        "apothecary": {
            "enabled": ("Request automatic healing", "bool"),
            "threshold_percent": ("Occupancy threshold (%) · 0 treats any wounds", "int"),
            "include": ("Only treat these troop types · blank treats all", "troops"),
            "exclude": ("Skip these troop types", "troops"),
            "reserves": ("Healing resource reserves", "counts"),
            "max_resource_spend": ("Healing spend limits", "counts"),
        },
        "apothecary.speedups": {
            "enabled": ("Allow owned speedups in healing plan", "bool"),
            "max_items_per_session": ("Speedup limit per session", "int"),
            "keep_items": ("Protected speedups", "int"),
        },
    },
    "Barracks": {
        "training": {
            "enabled": ("Request automatic training", "bool"),
            "queues": ("Designated queues", "names"),
            "include": ("Allowed troop types", "troops"),
            "exclude": ("Excluded troop types", "troops"),
            "priorities": ("Priority order", "troops"),
            "quantities": ("Manual batch sizes", "counts"),
            "auto_fill": ("Fill roster demand automatically", "bool"),
            "unit_reserves": ("Desired unit reserves", "counts"),
            "resource_reserves": ("Resource reserve floors", "counts"),
            "max_spend": ("Optional session resource spend limits", "counts"),
            "max_units": ("Optional session training unit limit", "session_limit"),
        },
    },
    "Gold Levy": {
        "levy": {
            "enabled": ("Request automatic gold levies", "bool"),
            "double_with_gems": ("Allow gems to double a levy", "bool"),
            "claim_sequence": ("First claims (free or double, comma-separated)", "levy_sequence"),
            "require_double": ("Require doubling after the first claims", "bool"),
            "max_claims_per_session": ("Session levy limit", "session_limit"),
            "max_gems_per_claim": ("Gem limit per doubled levy", "session_limit"),
            "max_gems_per_session": ("Session levy gem limit", "session_limit"),
            "gem_reserve": ("Protected gems", "int"),
        },
    },
    "Connection": {
        "": {
            "adb_path": ("ADB executable", "file"),
            "adb_serial": ("Android device or loopback serial", "text"),
            "adb_server_port": ("Local ADB server port", "int"),
            "display_id": ("Android display ID", "int"),
            "package": ("Game package", "text"),
            "capture_mode": ("ADB capture format", "choice", ("png", "raw")),
            "ocr_width": ("OCR width limit (pixels)", "int"),
            "ocr_threads": ("OCR worker threads", "int"),
            "shared_order_ocr": ("Faster sweep preview recognition", "bool"),
            "lag_seconds": ("Extra wait after inputs (seconds)", "float"),
            "search_from_stationed_armies": ("Search from stationed armies", "bool"),
            "search_rings": ("Search rings", "int"),
            "spots_to_compare": ("Spots to compare", "int"),
            "empty_spot_retry_minutes": ("Retry empty spots after (minutes)", "int"),
            "report_check_minutes": ("Retry overdue reports after (minutes)", "int"),
        },
    },
}
SECTION_NAMES = {
    "": "Session", " ": "Named jobs", "selection": "Commander selection",
    "selection.auto": "Rules for automatically filled slots", "safety": "Encounter requirements",
    "scoring": "Verified reward scoring", "caps": "Session caps",
    "troops": "Army composition", "refill": "Refill planner", "forts": "Fort preferences",
    "apothecary": "Healing planner", "apothecary.speedups": "Owned speedups",
    "training": "Training planner", "recall_speedups": "Return march speedups", "levy": "Gold Levy",
}
TOOLTIPS = {
    "session_id": "Keep the same ID to carry session limits across a restart.",
    "max_total_commanders": "Automatic fill needs a session ID and either a positive whole number or Unlimited. A numeric limit reserves places for named commanders.",
    "max_concurrent": "Default allows one march. Enter a positive whole number or choose Unlimited to use eligible game slots. Every march still requires verification.",
    "max_stamina": "Unlimited by default. Each commander still needs enough current stamina for the displayed order.",
    "max_runtime_minutes": "Unlimited runs until you pause or stop it. Enter minutes for a timed session.",
    "difficulty_mode": "Use a native label threshold or Unrestricted. Both use your mob levels and current troops without a power comparison.",
    "max_level": "Set minimum and maximum to the same level for exact targets. Native search starts at the maximum and can return lower levels.",
    "local_search_radius": "Applies when the headless runner is started with --local-home. Zero uses the home search origin.",
    "difficulty_filter_enabled": "On by default. Turning it off overrides the difficulty label, defender-power ceiling, and army-to-defender power ratio.",
    "allowed_difficulties": "This list applies to the legacy policy. An unreadable label blocks an order when its policy requires a label.",
    "min_supported_win_percent": "A lower confidence bound on verified past battles, not predicted odds.",
    "global_reserve": "Total units to leave outside the army, in addition to respecting each type's floor.",
    "ratio_basis": "Headcount uses actual troop numbers. Command capacity weights each troop by its command cost.",
    "ocr_width": "Downscale the image for text recognition; Android input coordinates keep their original scale.",
    "ocr_threads": "Four threads by default. Choose up to 16 or enter 0 for automatic thread selection.",
    "shared_order_ocr": "Read the sweep preview with fewer OCR passes. Turn off to compare with separate reads.",
    "capture_mode": "Raw captures can be faster. Unsupported Android formats fall back to PNG.",
}
