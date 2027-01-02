"""Deterministic selection, evidence gates and sweep telemetry."""
import math
import re
import unicodedata

from control import fields, integer, text


REWARDS = ("wood", "stone", "ore", "grain", "gold", "commander_xp", "fellowship_xp", "ring_xp", "gems", "mathom_coins")
OUTCOMES = ("victory", "defeat", "draw")
DIFFICULTY_ORDER = ("evenly matched", "overwhelming", "terrifying")
VERIFIED_DIFFICULTIES = frozenset(DIFFICULTY_ORDER)
DIFFICULTY_MODES = {"Unrestricted": None, **{f"{label.capitalize()} or easier": label for label in DIFFICULTY_ORDER}}
LEGACY_DIFFICULTY_MODE = "Existing label and power limits"
OBSERVATION_VERSION = 2
SCORE_REWARDS = ("mathom_coins", "gems", "commander_xp", "wood", "stone", "ore", "grain", "gold")
SWEEP_DEFAULTS = {"min_level": 1, "max_level": 99, "min_stamina": 10, "min_power": 0,
                  "max_march_minutes": 60, "avoid": []}


def normalized(name):
    decomposed = unicodedata.normalize("NFD", name)
    return "".join(char for char in decomposed if unicodedata.category(char) != "Mn").casefold().strip()


def troop_key(name):
    key = normalized(name)
    return "guardian" if key == "guardians" else key


def mob_type_matches(mob, mob_type):
    mob_words = " " + " ".join(re.findall(r"[^\W_]+", normalized(mob))) + " "
    words = " ".join(re.findall(r"[^\W_]+", normalized(mob_type)))
    return bool(words and f" {words} " in mob_words)


def target_commander_allowlist(plan, mob):
    matches = [{normalized(name) for name in rule["commanders"]}
               for mob_type, rule in plan.get("safety", {}).get("target_commanders", {}).items()
               if mob_type_matches(mob, mob_type)]
    return set.intersection(*matches) if matches else None


def target_commander_allowed(plan, mob, commander):
    """Every matching mob rule must permit the exact selected commander."""
    name = normalized(commander) if commander else ""
    allowed_commanders = target_commander_allowlist(plan, mob)
    if allowed_commanders is not None and name not in allowed_commanders:
        return False
    auto = plan.get("selection", {}).get("auto", {})
    named = next((row for row in plan.get("sweep", []) if normalized(row["commander"]) == name), {})
    allowed = named.get("mob_include", auto.get("mob_include", []))
    excluded = named.get("mob_exclude", auto.get("mob_exclude", []))
    return (not any(mob_type_matches(mob, kind) for kind in excluded)
            and (not allowed or any(mob_type_matches(mob, kind) for kind in allowed)))


def enabled(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label} must be true or false")


def counts(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    for name, count in value.items():
        text(name, label)
        integer(count, 0, 1_000_000_000, name)


def validate_difficulties(difficulties, label):
    if not isinstance(difficulties, list):
        raise ValueError(f"{label} must be an array")
    for difficulty in difficulties:
        text(difficulty, "difficulty label")
        if normalized(difficulty) not in VERIFIED_DIFFICULTIES:
            raise ValueError(f"difficulty label has no verified observation: {difficulty}")


def difficulty_filter_enabled(plan):
    return plan.get("safety", {}).get("difficulty_filter_enabled", True)


def encounter_mode(plan, commander=None):
    safety = plan.get("safety", {})
    default = safety.get("difficulty_mode", LEGACY_DIFFICULTY_MODE if difficulty_filter_enabled(plan) else "Unrestricted")
    if commander is None:
        return default
    name = normalized(commander)
    rule = next((row for row in plan.get("sweep", []) if normalized(row["commander"]) == name), {})
    return rule.get("difficulty_mode", default)


def global_mob_levels(plan):
    auto = plan.get("selection", {}).get("auto", {})
    safety = plan.get("safety", {})
    return {row_key: safety[setting] if setting in safety else auto.get(row_key, default)
            for row_key, setting, default in (("min_level", "min_mob_level", 1),
                                             ("max_level", "max_mob_level", 99))}


def encounter_allowed(plan, commander, difficulty):
    mode = encounter_mode(plan, commander)
    if mode == "Unrestricted":
        return True
    if difficulty not in VERIFIED_DIFFICULTIES:
        return False
    if mode in DIFFICULTY_MODES:
        return DIFFICULTY_ORDER.index(difficulty) <= DIFFICULTY_ORDER.index(DIFFICULTY_MODES[mode])
    default = plan.get("safety", {}).get("allowed_difficulties", ("evenly matched",))
    name = normalized(commander)
    rule = next((row for row in reversed(plan.get("sweep", [])) if normalized(row["commander"]) == name), {})
    return difficulty in {normalized(label) for label in rule.get("allowed_difficulties", default)}


def troop_counts(value, label):
    counts(value, label)
    result = {troop_key(name): count for name, count in value.items()}
    if len(result) != len(value):
        raise ValueError(f"{label} repeats a troop type")
    return result


def check_policy(plan, check_sweep_rule):
    if "session_id" in plan:
        text(plan["session_id"], "session_id")
    selection = plan.get("selection", {})
    safety = plan.get("safety", {})
    if not isinstance(safety, dict):
        raise ValueError("safety must be an object")
    fields(selection, {"mode", "include", "exclude", "auto_fill", "auto", "max_concurrent", "max_total_commanders"}, "selection")
    mode = selection.get("mode", "specified")
    if mode not in ("specified", "auto"):
        raise ValueError("selection.mode must be specified or auto")
    if "auto_fill" in selection:
        enabled(selection["auto_fill"], "selection.auto_fill")
        if "mode" in selection and selection["auto_fill"] != (mode == "auto"):
            raise ValueError("selection.mode and auto_fill disagree")
    auto_fill = selection.get("auto_fill", mode == "auto")
    include, exclude = selection_lists(plan)
    if "include" in selection and include & exclude:
        raise ValueError("selection.include and selection.exclude overlap")
    include -= exclude
    for key in ("max_concurrent", "max_total_commanders"):
        value = selection.get(key)
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{key} must be a positive integer or null for unlimited")
    cap = selection.get("max_total_commanders")
    if "max_total_commanders" in selection:
        text(plan.get("session_id"), "session_id is required with max_total_commanders")
        if cap is not None and len(include) > cap:
            raise ValueError("included commander count exceeds max_total_commanders")
    if auto_fill:
        if "max_total_commanders" not in selection:
            raise ValueError("auto_fill requires max_total_commanders or explicit null for unlimited")
        auto = selection.get("auto", {})
        fields(auto, {"min_level", "max_level", "min_stamina", "min_power", "min_troops", "max_march_minutes",
                      "avoid", "mob_include", "mob_exclude"}, "selection.auto")
        check_sweep_rule({**auto, "commander": "automatic"}, "sweep")
        required = {"allowed_difficulties", "min_verified_battles", "min_supported_win_percent", "max_losses_per_battle"}
        current_army = {"max_defender_power", "min_power_percent_of_defender", "allowed_difficulties"}
        if encounter_mode(plan) != LEGACY_DIFFICULTY_MODE:
            current_army.clear()
        if not (required <= safety.keys() or (current_army <= safety.keys() and "min_troops" in auto)):
            raise ValueError("auto_fill requires exact historical risk limits or current troop, difficulty and power limits")
    elif "auto" in selection:
        raise ValueError("selection.auto requires auto_fill")
    if "include" in selection and any(normalized(row["commander"]) not in include for row in plan.get("sweep", [])):
        raise ValueError("sweep overrides must name an included commander")

    sweep = plan.get("sweep", [])
    names = [normalized(row["commander"]) for row in sweep]
    for row, name in zip(sweep, names):
        if "difficulty_mode" in row and row["difficulty_mode"] not in (*DIFFICULTY_MODES, LEGACY_DIFFICULTY_MODE):
            raise ValueError(f"Invalid difficulty mode for {row['commander']}")
        if names.count(name) > 1:
            raise ValueError(f"Ambiguous difficulty override or roster entry for {row['commander']}")
        if "allowed_difficulties" in row:
            validate_difficulties(row["allowed_difficulties"], "sweep.allowed_difficulties")

    caps = plan.get("caps", {})
    fields(caps, {"max_stamina", "max_runtime_minutes", "stop_on_outcomes"}, "caps")
    if caps:
        text(plan.get("session_id"), "session_id is required with session caps")
    for key in ("max_stamina", "max_runtime_minutes"):
        if caps.get(key) is not None:
            integer(caps[key], 0, 1_000_000_000, key)
    stop_on_outcomes = caps.get("stop_on_outcomes", [])
    if not isinstance(stop_on_outcomes, list) or any(outcome not in OUTCOMES for outcome in stop_on_outcomes):
        raise ValueError("stop_on_outcomes must list victory, defeat, or draw")

    fields(safety, {"min_verified_battles", "min_supported_win_percent", "max_losses_per_battle",
                    "max_session_losses", "max_defender_power", "min_power_percent_of_defender",
                    "allowed_difficulties", "difficulty_filter_enabled", "difficulty_mode",
                    "min_mob_level", "max_mob_level", "target_commanders"}, "safety")
    target_rules = safety.get("target_commanders", {})
    if not isinstance(target_rules, dict):
        raise ValueError("target commander rules must map mob names to commander lists")
    keys = set()
    for mob_type, rule in target_rules.items():
        tokens = tuple(re.findall(r"[^\W_]+", normalized(mob_type)))
        if not tokens or tokens in keys:
            raise ValueError("target commander rules contain a blank or duplicate mob name")
        keys.add(tokens)
        fields(rule, {"commanders"}, mob_type)
        names = rule.get("commanders")
        if not isinstance(names, list) or not names:
            raise ValueError(f"{mob_type} must have at least one allowed commander")
        for name in names:
            text(name, f"{mob_type} allowed commander")
        if len({normalized(name) for name in names}) != len(names):
            raise ValueError(f"{mob_type} repeats an allowed commander")
    enabled(difficulty_filter_enabled(plan), "difficulty_filter_enabled")
    if "difficulty_mode" in safety and safety["difficulty_mode"] not in (*DIFFICULTY_MODES, LEGACY_DIFFICULTY_MODE):
        raise ValueError("Invalid global difficulty mode")
    for key in ("min_mob_level", "max_mob_level"):
        if key in safety:
            integer(safety[key], 1, 99, key)
    levels = global_mob_levels(plan)
    if levels["min_level"] > levels["max_level"]:
        raise ValueError("Global minimum mob level exceeds the maximum")
    for row in sweep:
        if row.get("min_level", levels["min_level"]) > row.get("max_level", levels["max_level"]):
            raise ValueError(f"Invalid mob level range for {row['commander']}")
    for key, maximum in (("min_verified_battles", 100), ("min_supported_win_percent", 100),
                         ("max_losses_per_battle", 1_000_000), ("max_session_losses", 1_000_000_000),
                         ("max_defender_power", 1_000_000_000)):
        if key in safety:
            integer(safety[key], 1 if key == "min_verified_battles" else 0, maximum, key)
    if "min_power_percent_of_defender" in safety:
        integer(safety["min_power_percent_of_defender"], 100, 1_000, "min_power_percent_of_defender")
    if "allowed_difficulties" in safety:
        allowed = safety["allowed_difficulties"]
        if not isinstance(allowed, list) or not allowed:
            raise ValueError("safety requires allowed_difficulties")
        validate_difficulties(allowed, "safety.allowed_difficulties")
    if "max_session_losses" in safety:
        text(plan.get("session_id"), "session_id is required with max_session_losses")
        if "max_losses_per_battle" not in safety:
            raise ValueError("max_session_losses requires max_losses_per_battle")

    scoring = plan.get("scoring", {})
    fields(scoring, {"min_verified_battles", "reward_weights", "resource_cost_weights", "loss_weight",
                     "stamina_weight", "minute_weight"}, "scoring")
    if scoring:
        if not safety.get("allowed_difficulties"):
            raise ValueError("scoring requires allowed_difficulties")
        integer(scoring.get("min_verified_battles", 3), 1, 100, "scoring.min_verified_battles")
        for key, allowed in (("reward_weights", set(SCORE_REWARDS)),
                             ("resource_cost_weights", {"wood", "stone", "ore", "grain", "gold"})):
            weights = scoring.get(key, {})
            fields(weights, allowed, key)
            counts(weights, key)
        for key in ("loss_weight", "stamina_weight", "minute_weight"):
            integer(scoring.get(key, 0), 0, 1_000_000, key)
        if not any(scoring.get("reward_weights", {}).values()):
            raise ValueError("scoring requires at least one positive reward weight")
        if scoring.get("stamina_weight", 1) + scoring.get("minute_weight", 1) == 0:
            raise ValueError("scoring requires a positive stamina or minute weight")

    refill = plan.get("refill", {})
    fields(refill, {"enabled", "reserves", "max_units_per_session"}, "refill")
    enabled(refill.get("enabled", False), "refill.enabled")
    troop_counts(refill.get("reserves", {}), "refill.reserves")
    if "max_units_per_session" in refill:
        integer(refill["max_units_per_session"], 0, 1_000_000, "max_units_per_session")
    if refill.get("enabled") and (not refill.get("reserves") or "max_units_per_session" not in refill):
        raise ValueError("automatic refill requires explicit reserves and a session refill cap")

    apothecary = plan.get("apothecary", {})
    fields(apothecary, {"enabled", "threshold_percent", "reserves", "max_resource_spend", "speedups",
                        "include", "exclude"}, "apothecary")
    enabled(apothecary.get("enabled", False), "apothecary.enabled")
    counts(apothecary.get("reserves", {}), "healing reserve resource")
    counts(apothecary.get("max_resource_spend", {}), "healing resource cap")
    treatment_names = []
    for key in ("include", "exclude"):
        names = apothecary.get(key, [])
        if not isinstance(names, list):
            raise ValueError(f"apothecary.{key} must be an array")
        for name in names:
            text(name, f"apothecary.{key}")
        troops = {troop_key(name) for name in names}
        if len(troops) != len(names):
            raise ValueError(f"apothecary.{key} repeats a troop type")
        treatment_names.append(troops)
    if treatment_names[0] & treatment_names[1]:
        raise ValueError("apothecary includes and excludes the same troop type")
    if "threshold_percent" in apothecary:
        integer(apothecary["threshold_percent"], 0, 100, "threshold_percent")
    if apothecary.get("enabled") and "threshold_percent" not in apothecary:
        raise ValueError("automatic healing requires an apothecary fullness threshold")
    speedups = apothecary.get("speedups", {})
    fields(speedups, {"enabled", "max_items_per_session", "keep_items"}, "apothecary.speedups")
    enabled(speedups.get("enabled", False), "apothecary.speedups.enabled")
    for key in ("max_items_per_session", "keep_items"):
        if key in speedups:
            integer(speedups[key], 0, 1_000_000, key)
    if speedups.get("enabled") and (
        not apothecary.get("enabled") or not {"max_items_per_session", "keep_items"} <= speedups.keys()
    ):
        raise ValueError("speedups require healing, an item cap and a protected item reserve")


def selection_lists(plan):
    selection = plan.get("selection", {})
    groups = []
    for key in ("include", "exclude"):
        values = selection.get(key, [row["commander"] for row in plan.get("sweep", [])] if key == "include" else [])
        if not isinstance(values, list):
            raise ValueError(f"selection.{key} must be an array")
        for name in values:
            text(name, f"selection.{key} commander")
        names = {normalized(name) for name in values}
        if len(names) != len(values):
            raise ValueError(f"selection.{key} repeats a commander")
        groups.append(names)
    return groups


def exclusions(plan):
    return selection_lists(plan)[1]


def configured_sweep_rules(plan):
    selection = plan.get("selection", {})
    includes, excludes = selection_lists(plan)
    named = {normalized(rule["commander"]): rule for rule in plan.get("sweep", [])}
    levels = global_mob_levels(plan)
    rules = [{**SWEEP_DEFAULTS, **levels, **named.get(name, {"commander": name})}
             for name in sorted(includes - excludes)]
    if selection.get("auto_fill", selection.get("mode") == "auto"):
        rules.append({**SWEEP_DEFAULTS, **selection.get("auto", {}), **levels})
    return rules


def sweep_target_block(rule, level, mob):
    if not rule["min_level"] <= level <= rule["max_level"]:
        return "mob level"
    if any(normalized(avoided) in normalized(mob) for avoided in rule["avoid"]):
        return "mob type"
    return ""


def roster_status(plan, names, commander):
    include, exclude = selection_lists(plan)
    name = normalized(commander)
    selection = plan.get("selection", {})
    auto_fill = selection.get("auto_fill", selection.get("mode") == "auto")
    if name in exclude:
        return "commander excluded"
    if name not in include and not auto_fill:
        return "not in the plan"
    cap = selection.get("max_total_commanders")
    if cap is not None and len(names) > cap:
        return "previous commander reservations exceed the new session cap"
    if cap is None or name in names:
        return ""
    reserved = include - exclude - set(names) - {name}
    if len(names) + len(reserved) >= cap:
        return "session commander limit (including reserved named slots)"
    return ""


def supported_win_floor(wins, samples):
    """One-sided 95% Wilson lower bound on the observed sample, not a forecast."""
    z = 1.6448536269514722
    fraction = wins / samples
    square = z * z
    margin = z * math.sqrt((fraction * (1 - fraction) + square / (4 * samples)) / samples)
    return max(0.0, (fraction + square / (2 * samples) - margin) / (1 + square / samples))


def comparable_reports(receipts, row, mob, defender_power):
    level, _, name = mob
    return [battle for battle in receipts
            if battle.get("observation_version") in (1, OBSERVATION_VERSION)
            and normalized(battle["commander"]) == normalized(row["name"])
            and normalized(battle["mob"]) == normalized(name) and battle["level"] == level
            and battle.get("defender_power") == defender_power
            and battle.get("power") == row["power"]
            and row.get("level") is not None and battle.get("commander_level") == row["level"]]


def historical_gate(criteria, comparable, mob, defender_power, remaining_losses, *, enforce_power_limit=True):
    if not criteria:
        return ""
    if type(defender_power) is not int or defender_power <= 0 or not mob[2].strip():
        return "target stats unreadable"
    if enforce_power_limit and defender_power > criteria.get("max_defender_power", float("inf")):
        return "defender exceeds power limit"
    if not ({"min_verified_battles", "min_supported_win_percent", "max_losses_per_battle"} & criteria.keys()):
        return ""
    need = criteria.get("min_verified_battles", 1)
    if len(comparable) < need:
        return "insufficient comparable verified battles"
    minimum = criteria.get("min_supported_win_percent")
    wins = sum(battle["result"] == "victory" for battle in comparable)
    if minimum is not None and supported_win_floor(wins, len(comparable)) * 100 < minimum:
        return "verified win history below threshold"
    limit = criteria.get("max_losses_per_battle")
    if limit is not None:
        losses = [battle.get("losses") for battle in comparable]
        if any(type(loss) is not int or loss < 0 for loss in losses):
            return "verified loss counts unavailable"
        if max(losses) > limit:
            return "verified losses exceed limit"
        if "max_session_losses" in criteria and (remaining_losses is None or remaining_losses < limit):
            return "insufficient verified session loss budget"
    return ""


def target_score(settings, samples, stamina, seconds):
    """Rank comparable verified returns. Missing values are not modeled as zero."""
    if not settings:
        return None
    gains = {key: weight for key, weight in settings["reward_weights"].items() if weight}
    costs = {key: weight for key, weight in settings.get("resource_cost_weights", {}).items() if weight}
    loss_weight = settings.get("loss_weight", 0)
    profits = []
    for sample in samples:
        earned = sample.get("rewards", {})
        spent = sample.get("resource_costs", {})
        loss = sample.get("losses")
        amounts = [earned.get(key) for key in gains] + [spent.get(key) for key in costs]
        if loss_weight:
            amounts.append(loss)
        if any(type(amount) is not int or amount < 0 for amount in amounts):
            continue
        profit = sum(weight * earned[key] for key, weight in gains.items())
        profit -= sum(weight * spent[key] for key, weight in costs.items())
        if loss_weight:
            profit -= loss_weight * loss
        profits.append(profit)
    if len(profits) < settings.get("min_verified_battles", 3):
        return None
    effort = stamina * settings.get("stamina_weight", 1) + seconds / 60 * settings.get("minute_weight", 1)
    return sum(profits) / len(profits) / effort if effort > 0 else None


def metrics():
    return {"completed": 0, "spent_stamina": 0, "first_dispatch_at": None, "last_battle_at": None, "outcomes": {outcome: 0 for outcome in OUTCOMES}, "commanders": {},
            "rewards": {key: empty_total() for key in REWARDS},
            "resource_costs": {key: empty_total() for key in REWARDS}, "losses": empty_total(),
            "wounded": empty_total(), "dead": empty_total()}


def empty_total():
    return {"known_total": 0, "verified_receipts": 0, "unreadable_receipts": 0}


def reward_totals(totals):
    prior = totals["rewards"]
    return {key: prior.get(key, {**empty_total(), "unreadable_receipts": totals["completed"]}) for key in REWARDS}


def add_total(total, amount):
    if type(amount) is int and amount >= 0:
        total["known_total"] += amount
        total["verified_receipts"] += 1
    else:
        total["unreadable_receipts"] += 1


def record_metrics(totals, receipt):
    totals["rewards"] = reward_totals(totals)
    totals["completed"] += 1
    totals["spent_stamina"] = totals.get("spent_stamina", 0) + receipt["cost"]
    first = totals.get("first_dispatch_at")
    totals["first_dispatch_at"] = min(first, receipt["attempted_at"]) if first is not None else receipt["attempted_at"]
    totals["last_battle_at"] = max(totals.get("last_battle_at") or 0, receipt["reported_at"])
    totals["outcomes"][receipt["result"]] += 1
    commander = totals["commanders"].setdefault(normalized(receipt["commander"]), {
        "name": receipt["commander"], "completed": 0, "commander_xp": empty_total(), "losses": empty_total(),
    })
    commander["completed"] += 1
    cost_totals = totals.setdefault("resource_costs", {})
    for key in REWARDS:
        add_total(totals["rewards"][key], receipt.get("rewards", {}).get(key))
        if key not in cost_totals:
            cost_totals[key] = empty_total()
            cost_totals[key]["unreadable_receipts"] = totals["completed"] - 1
        add_total(cost_totals[key], receipt.get("resource_costs", {}).get(key))
    add_total(commander["commander_xp"], receipt.get("rewards", {}).get("commander_xp"))
    add_total(totals["losses"], receipt.get("losses"))
    add_total(commander["losses"], receipt.get("losses"))
    casualties = receipt.get("casualties") or {}
    for category in ("wounded", "dead"):
        for target in (totals, commander):
            if category not in target:
                target[category] = empty_total()
                target[category]["unreadable_receipts"] = target["completed"] - 1
            add_total(target[category], casualties.get(category))


def reward_rates(totals, now):
    first = totals.get("first_dispatch_at")
    hours = max(0, now - first) / 3600 if first is not None else 0
    stamina = totals.get("spent_stamina", 0)
    by_type = {}
    for key, entry in totals["rewards"].items():
        complete = not entry["unreadable_receipts"]
        verified = entry["known_total"]
        costs = totals.get("resource_costs", {}).get(key)
        net = verified - costs["known_total"] if complete and costs and not costs["unreadable_receipts"] else None
        by_type[key] = {"per_stamina": verified / stamina if complete and stamina else None,
                        "per_hour": verified / hours if complete and hours else None,
                        "net_per_stamina": net / stamina if net is not None and stamina else None,
                        "net_per_hour": net / hours if net is not None and hours else None}
    return by_type


def available_commands(requested, marches, pending):
    """Hold the current submission boundary and count all reserved march slots."""
    if pending is not None:
        return 0
    if requested is None:
        return math.inf
    return max(0, requested - len(marches))


def outbound_marches(marches, now):
    """Use confirmed, unexpired outbound timers without releasing journal reservations."""
    return [march for march in marches if type(march.get("eta_at")) in (int, float)
            and math.isfinite(march["eta_at"]) and march["eta_at"] > now
            and march.get("report_checked_at") is None and not march.get("dispatch_unverified")]


def occupied(marches, commander=None, coordinates=None):
    return any(
        (commander is not None and normalized(march["commander"]) == normalized(commander))
        or (coordinates is not None and march["coordinates"] == list(coordinates))
        for march in marches
    )


def profitable_targets(settings, history):
    """Order target classes by comparable verified net return. Recheck current stats before sending."""
    groups = {}
    for battle in history:
        if battle.get("observation_version") != OBSERVATION_VERSION or not battle.get("defender_power"):
            continue
        key = (normalized(battle["commander"]), normalized(battle["mob"]), battle["level"],
               battle.get("commander_level"), battle["power"], battle["defender_power"])
        groups.setdefault(key, []).append(battle)
    wanted = {}
    for key, reports in groups.items():
        units = len(reports)
        stamina = sum(report["cost"] for report in reports) / units
        seconds = sum(max(1, report["reported_at"] - report["attempted_at"]) for report in reports) / units
        score = target_score(settings, reports, stamina, seconds)
        if score is not None and score > 0:
            target = key[2], key[1]
            wanted[target] = max(score, wanted.get(target, 0))
    return wanted
