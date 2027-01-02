"""Exact maintenance transitions shared by the runner and deterministic device fixtures."""
from copy import deepcopy
from math import isfinite

from control import ControlChanged, InputNotInvoked, atomic_json, read_object
from maintenance import (
    allocate_troops, apothecary_due, choose_healing, choose_levy, choose_owned_recall_item, choose_training, due_training_slot,
    eligible_treatment, fort_reinforcement_plan, levy_limit, recall_rules, reconcile_training, required_levy_mode,
    required_troop_types, training_resource_available, training_units_remaining, treatment_grain_budget, troop_override,
)
from policy import normalized, roster_status, selection_lists, troop_counts, troop_key
from troop_ratios import ratio_mix_details


KINDS = ("refill", "training", "heal", "owned_speedup", "recall_speedup", "levy")
LEVY_QUEUE = "gold_levy"
INTENT_FIELDS = {
    "refill": {"commander", "capacity", "allocation", "army_before", "stock_before"},
    "training": {"queue_id", "previous_job_id", "troop", "quantity", "spend"},
    "heal": {"queue_id", "previous_job_id", "selection", "units", "spend", "duration_seconds"},
    "owned_speedup": {"queue_id", "job_id", "item", "owned_before", "item_seconds"},
    "levy": {"queue_id", "offer_id", "claims_before", "mode", "gold", "gem_cost", "gems_before"},
    "recall_speedup": {"queue_id", "job_id", "commander", "destination", "remaining_before"},
}


def count_map(value):
    return (isinstance(value, dict) and all(isinstance(k, str) and k.strip()
            and type(v) is int and v >= 0 for k, v in value.items()))


def name(value):
    return isinstance(value, str) and bool(value.strip())


def map_point(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(coord) is int and 0 <= coord <= 9999 for coord in value))


def exact_job(job, state):
    return isinstance(job, dict) and name(job.get("id")) and job.get("state") == state


def return_job_identity(order):
    return f"return:{order['attempted_at']:.6f}"


def fresh(observed, now):
    stamp = observed.get("observed_at") if isinstance(observed, dict) else None
    return type(stamp) in (int, float) and isfinite(stamp) and now - 5 <= stamp <= now


def native_refill_enabled(plan, commander=None):
    if plan.get("refill", {}).get("enabled") is False:
        return False
    troops = plan.get("troops", {})
    key = normalized(commander or "")
    override = next((rule for name, rule in troops.get("commanders", {}).items()
                     if normalized(name) == key), {})
    legacy = any(normalized(row["commander"]) == key for row in plan.get("outfit", ()))
    return not legacy and not any(policy.get(field) for policy in (troops, override)
                                  for field in ("manual", "ratios", "include", "exclude", "remove"))


def refill_troop_policy(plan, commander):
    troop_settings = plan.get("troops", {})
    base = {key: value for key, value in troop_settings.items() if key != "commanders"}
    override = next((value for key, value in troop_settings.get("commanders", {}).items()
                     if normalized(key) == normalized(commander)), {})
    settings = plan.get("refill", {})
    return troop_override(troop_override({"reserves": settings.get("reserves", {})}, base), override)


def formation_refill_policy(plan, commander):
    rules = refill_troop_policy(plan, commander)
    if "ratios" not in rules and "auto_fill" not in rules and not rules.get("manual"):
        rules["auto_fill"] = True
    return rules


def native_refill_limits(plan, commander):
    rules = refill_troop_policy(plan, commander)
    settings = plan.get("refill", {})
    limit = settings.get("max_units_per_session")
    if limit is not None or rules["global_reserve"] or any(rules["reserves"].values()):
        return limit, rules
    return None


def native_refill_preview(plan, observed, totals):
    commander = observed["commander"]
    if not native_refill_enabled(plan, commander):
        return None
    used, capacity, troops = (observed.get(field) for field in ("command_used", "capacity", "troop_count"))
    if not (type(used) is type(capacity) is type(troops) is int and 0 <= used < capacity and troops >= 0):
        return None
    formations = observed.get("formations")
    if troops == 0 and not (type(formations) is int and formations > 0
                            and observed.get("native_control_verified") is True):
        return None
    baseline = {"native": True, "commander": commander, "capacity": capacity, "command_before": used,
                "troops_before": troops}
    if troops == 0:
        baseline["formations_before"] = formations
    try:
        limits = native_refill_limits(plan, commander)
        if limits is None and observed.get("native_control_verified") is True:
            return {**baseline, "max_gain": None}
        stock = troop_counts(observed.get("positioned_stock"), "auto refill positioned stock")
        costs = troop_counts(observed.get("positioned_cost", {}), "auto refill command costs")
        if not any(stock.values()):
            return None
    except ValueError:
        return None
    exposures = {}
    maximum = None
    if stock.keys() == costs.keys() and all(costs.values()):
        cheapest = min(costs.values())
        spare = max(0, capacity * 100 - troops * cheapest)
        exposures = {troop: min(stock[troop], spare // cost) for troop, cost in costs.items()}
        maximum = min(sum(exposures.values()), spare // cheapest)
    if limits is not None:
        limit, rules = limits
        if observed.get("positioned_stock_complete") is False or not maximum:
            return None
        if any(stock[troop] - needed < rules["reserves"].get(troop, 0)
               for troop, needed in exposures.items() if needed):
            return None
        if rules["global_reserve"] and sum(stock.values()) - maximum < rules["global_reserve"]:
            return None
        if limit is not None and maximum > limit - totals["refill_units"]:
            return None
    return {**baseline, "max_gain": maximum}


def refill_preview(plan, observed, totals, subject, roster):
    settings = plan.get("refill", {})
    commander = observed.get("commander")
    include, _ = selection_lists(plan)
    roster = roster or {"named": include, "verified_auto": set(), "reserved": []}
    if plan.get("paused") or observed.get("ready") is not True or not name(commander):
        return None
    key = normalized(commander)
    if ((subject is not None and key != subject) or key not in roster["named"] | roster["verified_auto"]
            or roster_status(plan, roster["reserved"], commander)):
        return None
    if settings.get("max_units_per_session") is not None and totals.get("refill_quantity_unverified"):
        return None
    if observed.get("native_fort") is True or observed.get("native_outfit") is True:
        return formation_refill_preview(plan, observed, totals)
    if observed.get("in_town") is not True:
        return None
    if observed.get("native") is True:
        return native_refill_preview(plan, observed, totals)
    if not settings.get("enabled"):
        return None
    if observed.get("complete_roster") is not True:
        return None
    if not isinstance(observed.get("eligible"), (list, tuple)) or not all(map(name, observed["eligible"])):
        return None
    troop_settings = plan.get("troops", {})
    base = {k: v for k, v in troop_settings.items() if k != "commanders"}
    overrides = {normalized(k): v for k, v in troop_settings.get("commanders", {}).items()}
    try:
        army, stock, costs, selection = (troop_counts(observed.get(field), f"observed refill {field}")
                                         for field in ("army", "stock", "command_cost", "selection"))
        shared = troop_override({"reserves": settings["reserves"]}, base)
        policy = troop_override(shared, overrides.get(key, {}))
        if any(troop_key(name) not in stock for name in policy.get("ratios", {})):
            return None
        allocation = allocate_troops(policy, observed.get("capacity"), army, stock, costs,
                                     observed["eligible"], settings["max_units_per_session"] - totals["refill_units"])
    except ValueError:
        return None
    if selection != allocation:
        return None
    details = {"commander": commander, "capacity": observed["capacity"], "allocation": allocation,
               "army_before": army, "stock_before": stock}
    if policy.get("ratios"):
        final = {**army, **{name: army.get(name, 0) + count for name, count in allocation.items()}}
        details["ratio"] = ratio_mix_details(policy, final, costs)
    return details


def formation_refill_preview(plan, observed, totals):
    """Check an exact native replacement draft for the settlement or a fort."""
    settings = plan.get("refill", {})
    at_fort = observed.get("native_fort") is True
    in_town = observed.get("native_outfit") is True
    complete = observed.get("formation_complete", observed.get("complete_roster"))
    if (at_fort == in_town or settings.get("enabled") is False or complete is not True
            or not isinstance(observed.get("eligible"), (list, tuple)) or not all(map(name, observed["eligible"]))):
        return None
    if at_fort:
        if (observed.get("in_town") is True or not map_point(observed.get("fort"))
                or observed.get("reinforce_enabled") is not True):
            return None
    elif observed.get("in_town") is not True or observed.get("outfit_enabled") is not True:
        return None

    commander = observed["commander"]
    limit = settings.get("max_units_per_session")
    remaining = None if limit is None else max(0, limit - totals["refill_units"])
    capacity, slots = observed.get("capacity"), observed.get("formation_slots")
    if type(capacity) is not int or capacity <= 0 or type(slots) is not int or slots <= 0:
        return None
    try:
        rules = formation_refill_policy(plan, commander)
        before, stock, offered, draft = (troop_counts(observed.get(field), f"formation {field}")
                                         for field in ("army", "stock", "selection", "formation_draft"))
    except ValueError:
        return None

    anchor = observed.get("retained_slot")
    anchor = troop_key(anchor) if at_fort and name(anchor) else None
    if (not 0 < len(draft) <= slots or len(before) > slots or not offered
            or at_fort and (anchor not in before or anchor not in draft)):
        return None

    allowed = {troop_key(troop) for troop in observed["eligible"]}
    excludes = {troop_key(troop) for troop in rules.get("exclude", ())}
    required = required_troop_types(rules)
    removed = {troop: count for troop, count in before.items() if troop not in draft}
    manual = rules.get("manual", {})
    reserves = rules["reserves"]
    allowed_removals = {troop for troop in removed if troop in excludes or manual.get(troop) == 0
                        or (troop in stock and stock[troop] <= reserves.get(troop, 0))}
    stocked_replacements = removed.keys() - allowed_removals
    slots_needed = max(0, len(before) - len(allowed_removals) + len(required - before.keys()) - slots)
    returned = {troop for troop, count in removed.items() if count}
    transferred = returned | offered.keys()
    if (not transferred <= stock.keys() or len(stocked_replacements) > slots_needed
            or not offered.keys() <= allowed - excludes or not required <= {troop for troop, count in draft.items() if count}
            or (not rules.get("auto_fill") and not rules.get("ratios") and not offered.keys() <= required)
            or any(draft.get(troop, 0) for troop in excludes)
            or any(draft.get(troop, 0) != count for troop, count in manual.items())):
        return None
    retained = {troop: count for troop, count in before.items() if troop not in removed}
    expected = {**retained, **{troop: retained.get(troop, 0) + count for troop, count in offered.items()}}
    amounts = sum(offered.values())
    if (expected != draft or not all(offered.values())
            or any(amount > stock[troop] - reserves.get(troop, 0) for troop, amount in offered.items())
            or sum(stock.values()) + sum(removed.values()) - amounts < rules["global_reserve"]
            or remaining is not None and amounts > remaining):
        return None

    details = {"commander": commander, "capacity": capacity, "removed_slots": removed,
               "army_before": before, "stock_before": stock, "army_after": draft, "allocation": offered}
    if rules.get("ratios"):
        try:
            costs = observed["command_cost"]
            if at_fort:
                wanted = fort_reinforcement_plan(rules, capacity, before, stock, costs, observed["eligible"],
                                                 remaining, slots)
                if draft != wanted["formation"]:
                    return None
                allocation = wanted["allocation"]
            else:
                available = sum(stock.values()) if remaining is None else remaining
                native_units = observed.get("command_capacity_units")
                command = capacity if native_units is None else native_units
                limit = min(capacity, available) if native_units is None else available
                allocation = allocate_troops(rules, command, retained, stock, costs, observed["eligible"],
                                              limit, allow_partial=True)
            if offered != allocation:
                return None
            details["ratio"] = ratio_mix_details(rules, draft, troop_counts(costs, "observed command costs"))
        except (KeyError, ValueError):
            return None

    scope = {"native_fort": True, "fort": observed["fort"], "anchor": anchor} if at_fort else {"native_outfit": True}
    # Keep the expected exact reserve readback scoped to types this draft transfers.
    stock_after = {troop: stock[troop] + removed.get(troop, 0) - offered.get(troop, 0)
                   for troop in sorted(transferred)}
    return {**details, **scope, "stock_after": stock_after}


def formation_refill_receipt(intent, observed):
    if observed.get("native_saved") is not True or observed.get("commander") != intent["commander"]:
        return None
    if intent.get("native_fort") is True:
        if observed.get("fort") != intent["fort"]:
            return None
        scope = {"fort": intent["fort"], "anchor": intent["anchor"]}
    else:
        if observed.get("in_town") is not True:
            return None
        scope = {"in_town": True}
    try:
        army = troop_counts(observed.get("army"), "native saved formation")
        if army != intent["army_after"]:
            return None
        # Older fortified intents recorded the exact named formation only.
        if "stock_after" not in intent:
            return {"army": army, **scope}
        observed_stock = troop_counts(observed.get("stock"), "native saved reserves")
        stock = {troop: observed_stock.get(troop) for troop in intent["stock_after"]}
        if stock != intent["stock_after"]:
            return None
    except ValueError:
        return None
    return {"army": army, **scope, "stock": stock}


def native_training_preview(settings, observed, totals):
    preview = observed.get("preview")
    if not isinstance(preview, dict) or set(preview) != {"troop", "quantity", "spend"}:
        return None
    troop, quantity, cost = preview["troop"], preview["quantity"], preview["spend"]
    if (not name(troop) or type(quantity) is not int or quantity <= 0 or not count_map(cost) or not cost
            or troop not in observed["stock"]):
        return None
    includes = {troop_key(unit) for unit in settings.get("include", [])}
    excludes = {troop_key(unit) for unit in settings.get("exclude", [])}
    key = troop_key(troop)
    target = settings.get("quantities", {}).get(troop)
    if target is None or key in excludes or (includes and key not in includes):
        return None
    remaining = training_units_remaining(settings, totals["trained"])
    if quantity != (target if remaining is None else min(target, remaining)):
        return None
    resources, spent = observed["resources"], totals["training_spend"]
    if any(value <= 0 or value > training_resource_available(settings, resource, resources, spent)
           for resource, value in cost.items()):
        return None
    return preview


def proposal(kind, plan, observed, totals, *, subject=None, roster=None):
    """Build the intent from a complete observed preview and the live plan's budgets."""
    if plan.get("paused") or observed.get("ready") is not True:
        return None
    if kind == "refill":
        return refill_preview(plan, observed, totals, subject, roster)

    job = observed.get("job")
    if kind == "recall_speedup":
        return recall_preview(plan, observed, totals, subject, roster)
    if kind == "levy":
        if not exact_job(job, "free") or job["id"] != LEVY_QUEUE:
            return None
        choice = choose_levy(plan.get("levy", {}), observed, totals)
        if choice is None:
            return None
        details = {"queue_id": LEVY_QUEUE, **choice}
        if observed.get("verified_ui") is True:
            gold = observed.get("gold_owned")
            native = observed.get("native_offer") is True
            if not native and (type(gold) is not int or gold < 0):
                return None
            details.update(verified_ui=True, gold_before=gold)
            if native:
                display = observed.get("gold_display")
                if not name(display):
                    return None
                details.update(native_offer=True, gold_display_before=display)
        return details
    if kind == "training":
        settings = plan.get("training", {})
        if (not settings.get("enabled") or not exact_job(job, "free") or job["id"] not in settings["queues"]
                or (subject is not None and job["id"] != subject)):
            return None
        if not all(count_map(observed.get(key)) for key in ("stock", "resources", "demand")):
            return None
        if observed.get("verified_ui") is True:
            batch = native_training_preview(settings, observed, totals)
            if batch is None:
                return None
            duration, stock, position = (observed.get(key) for key in
                                          ("training_duration_seconds", "training_stock_before", "training_position"))
            if (type(duration) is not int or duration <= 0 or stock != observed["stock"][batch["troop"]]
                    or not isinstance(position, list) or len(position) != 2
                    or not all(type(value) in (int, float) and isfinite(value) for value in position)):
                return None
            return {**batch, "queue_id": job["id"], "previous_job_id": job.get("job_id"),
                    "verified_ui": True, "training_duration_seconds": duration,
                    "training_stock_before": stock, "training_position": position}
        recipes = observed.get("recipes")
        if not isinstance(recipes, dict) or not all(name(k) and count_map(v) for k, v in recipes.items()):
            return None
        minimum_batches = observed.get("minimum_batches", {})
        if (not count_map(minimum_batches) or not minimum_batches.keys() <= recipes.keys()
                or any(not 1 <= size <= 1_000_000 for size in minimum_batches.values())):
            return None
        batch = choose_training(settings, observed["stock"], observed["resources"], totals["training_spend"],
                                totals["trained"], observed["demand"], recipes, minimum_batches=minimum_batches)
        preview = observed.get("preview")
        if (batch and isinstance(preview, dict) and type(preview.get("quantity")) is int
                and count_map(preview.get("spend")) and preview == batch):
            return {**batch, "queue_id": job["id"], "previous_job_id": job.get("job_id")}
        return None

    settings = plan.get("apothecary", {})
    if kind == "owned_speedup":
        if not exact_job(job, "busy") or not name(job.get("job_id")) or not name(observed.get("item")):
            return None
        seconds = observed.get("item_seconds")
        if type(seconds) is not int or seconds <= 0 or observed.get("uses_owned_item") is not True:
            return None
        choice = choose_healing(settings, {**observed, "job_active": True}, {}, totals["speedups"])
        if choice:
            details = {"queue_id": job["id"], "job_id": job["job_id"], "item": observed["item"],
                       "owned_before": observed["owned_speedups"], "item_seconds": seconds}
            if observed.get("verified_ui") is True:
                remaining, units = observed.get("remaining_seconds"), observed.get("active_units")
                if type(remaining) is not int or remaining <= seconds or type(units) is not int or units <= 0:
                    return None
                details.update(verified_ui=True, remaining_before=remaining, active_units=units)
            return details
        return None

    if kind == "heal" and exact_job(job, "free"):
        selected, wounded = observed.get("selection"), observed.get("wounded")
        costs, resources = observed.get("heal_cost"), observed.get("resources")
        mode = observed.get("native_treatment")
        if mode in ("all", "affordable"):
            if (settings.get("include") or settings.get("exclude") or observed.get("verified_ui") is not True
                    or job["id"] != "apothecary" or (settings["threshold_percent"] and not apothecary_due(
                        settings, observed.get("used"), observed.get("capacity")))
                    or not count_map(costs) or set(costs) != {"grain"} or not count_map(resources)):
                return None
            budget = treatment_grain_budget(settings, resources.get("grain"), totals["heal_spend"])
            duration = observed.get("duration_seconds")
            if budget is None or not 0 < costs["grain"] <= budget or type(duration) is not int or duration <= 0:
                return None
            full = observed.get("unaffordable_full_grain")
            if mode == "affordable" and (type(full) is not int or not budget < full):
                return None
            known = selected if count_map(selected) and all(selected.values()) else {}
            details = {"queue_id": job["id"], "previous_job_id": job.get("job_id"), "selection": known,
                       "units": sum(known.values()) if known else None, "spend": costs, "duration_seconds": duration,
                       "verified_ui": True, "native_treatment": mode}
            if mode == "affordable":
                details["unaffordable_full_grain"] = full
            return details
        if not all(count_map(data) for data in (selected, wounded, costs, resources)) or not selected or not any(costs.values()):
            return None
        if any(units <= 0 or wounded.get(troop, 0) < units for troop, units in selected.items()):
            return None
        full_grain = observed.get("unaffordable_full_grain")
        if observed.get("verified_ui") is True:
            eligible = {troop: units for troop, units in wounded.items() if units and eligible_treatment(settings, troop)}
            if not selected.keys() <= eligible.keys():
                return None
            if selected != eligible:
                budget = treatment_grain_budget(settings, resources.get("grain"), totals["heal_spend"])
                if (set(costs) != {"grain"} or type(full_grain) is not int or budget is None
                        or not 0 < costs["grain"] <= budget < full_grain):
                    return None
        duration = observed.get("duration_seconds")
        if type(duration) is not int or duration <= 0:
            return None
        choice = choose_healing(settings, {**observed, "heal_units": sum(selected.values())}, totals["heal_spend"], 0)
        if choice and choice["action"] == "heal":
            details = {"queue_id": job["id"], "previous_job_id": job.get("job_id"), "selection": selected,
                       "units": choice["units"], "spend": choice["spend"], "duration_seconds": duration}
            if observed.get("verified_ui") is True:
                details["verified_ui"] = True
                if selected != eligible:
                    details["unaffordable_full_grain"] = full_grain
            return details
    return None


def recall_preview(plan, observed, totals, subject, roster):
    config = plan.get("recall_speedups", {})
    job = observed.get("job")
    commander = observed.get("commander")
    if not config.get("enabled") or not name(commander) or not exact_job(job, "returning"):
        return None
    include, _ = selection_lists(plan)
    scope = roster or {"named": include, "verified_auto": set(), "reserved": []}
    key = normalized(commander)
    routes = scope.get("return_routes")
    known = key in (routes if routes is not None else scope["named"] | scope["verified_auto"])
    if (subject is not None and subject != key) or not known or roster_status(plan, scope["reserved"], commander):
        return None
    if routes is not None and any(job.get(field) != routes[key][field] for field in ("origin", "destination")):
        return None
    before, destination = job.get("remaining_seconds"), job.get("destination")
    rules = recall_rules(config, commander)
    if (not rules["enabled"] or not name(job.get("job_id")) or not map_point(destination)
            or type(before) is not int or before < rules["min_remaining_seconds"]):
        return None
    eligible = observed.get("eligible_items")
    if not isinstance(eligible, dict) or any(not name(item) or not isinstance(data, dict)
                                             or type(data.get("count")) is not int or data["count"] < 0
                                             or type(data.get("seconds")) is not int or data["seconds"] <= 0
                                             for item, data in eligible.items()):
        return None
    if len({normalized(item) for item in eligible}) != len(eligible):
        return None
    details = {"queue_id": job["id"], "job_id": job["job_id"], "commander": commander,
               "destination": destination, "remaining_before": before}
    if routes is not None:
        origin = job.get("origin")
        if not map_point(origin) or origin == destination:
            return None
        details["origin"] = origin
    cap = config.get("max_items_per_session")
    item_budget = cap is None or totals["recall_speedups"] < cap
    item = choose_owned_recall_item(rules, eligible, before) if item_budget else None
    cost = observed.get("gem_cost")
    if item is not None:
        offered = (observed.get("item"), observed.get("owned_speedups"), observed.get("item_seconds"))
        if (observed.get("uses_owned_item") is not True or type(cost) is not int or cost != 0
                or any(type(value) is not int for value in offered[1:]) or offered != item):
            return None
        return {**details, "item": item[0], "owned_before": item[1], "item_seconds": item[2]}
    gems = observed.get("gems_owned")
    cap = config.get("max_gems_per_session")
    inventory_checked = (not item_budget or observed.get("inventory_complete") is True
                         or (rules["restrict_items"]
                             and {normalized(label) for label in rules["priorities"]}
                             <= {normalized(label) for label in eligible}))
    if (rules["gems_enabled"] and inventory_checked
            and observed.get("uses_owned_item") is False and observed.get("instant_return") is True
            and type(gems) is int and type(cost) is int and 0 < cost <= gems
            and (cap is None or cost + totals.get("recall_gems", 0) <= cap)):
        return {**details, "payment": "gems", "gem_cost": cost, "gems_before": gems}
    return None


def confirmation(intent, observed):
    """Accept only a positive proof of the exact action; a timeout or empty screen is ambiguous."""
    if observed["observed_at"] < intent["at"]:
        return None
    kind = intent["kind"]
    if kind == "refill":
        if intent.get("native_fort") is True or intent.get("native_outfit") is True:
            return formation_refill_receipt(intent, observed)
        if intent.get("native") is True:
            count, used = observed.get("troop_count"), observed.get("command_used")
            gained = count - intent["troops_before"] if type(count) is int else 0
            if (observed.get("in_town") is True and observed.get("commander") == intent["commander"]
                    and observed.get("capacity") == intent["capacity"] and type(used) is int
                    and intent["command_before"] <= used <= intent["capacity"]
                    and gained > 0):
                return {"troops_added": gained, "troop_count": count, "command_used": used,
                        "full": used == intent["capacity"], "estimated_max_gain": intent["max_gain"],
                        "exceeds_estimated_gain": (gained > intent["max_gain"]
                                                  if intent["max_gain"] is not None else None)}
            return None
        if (observed.get("saved") is not True or observed.get("commander") != intent["commander"]
                or observed.get("capacity") != intent["capacity"]):
            return None
        try:
            army, stock, allocation = (troop_counts(intent[field], f"refill intent {field}")
                                       for field in ("army_before", "stock_before", "allocation"))
            saved_army = troop_counts(observed.get("army"), "saved army")
            saved_stock = troop_counts(observed.get("stock"), "saved reserves")
        except ValueError:
            return None
        for troop, amount in allocation.items():
            if amount <= 0 or amount > stock.get(troop, 0):
                return None
            army[troop] = army.get(troop, 0) + amount
            stock[troop] -= amount
        if saved_army == army and saved_stock == stock:
            return {"army": army}
        return None

    if kind == "levy":
        if intent["mode"] == "entry":
            return None
        receipt = observed.get("levy_receipt")
        if (not isinstance(receipt, dict) or not name(receipt.get("id"))
                or receipt.get("offer_id") != intent["offer_id"]
                or type(receipt.get("gold")) is not int or receipt["gold"] <= 0
                or (intent.get("native_offer") is not True and receipt["gold"] != intent["gold"])
                or type(receipt.get("gem_cost")) is not int or receipt["gem_cost"] != intent["gem_cost"]
                or type(observed.get("claims_remaining")) is not int
                or observed["claims_remaining"] != intent["claims_before"] - 1):
            return None
        if (type(intent["gems_before"]) is not int or type(observed.get("gems_owned")) is not int
                or observed["gems_owned"] != intent["gems_before"] - intent["gem_cost"]):
            return None
        if intent.get("native_offer") is True:
            if (receipt.get("native_success") is not True or receipt.get("mode") != intent["mode"]
                    or not name(observed.get("gold_display"))):
                return None
            before, after = intent.get("gold_before"), observed.get("gold_owned")
            return {"application_id": receipt["id"], "gold": receipt["gold"], "gems_spent": receipt["gem_cost"],
                    "gold_display_before": intent["gold_display_before"], "gold_display_after": observed["gold_display"],
                    "gold_source": "accepted native per-levy quote",
                    "gold_wallet_delta_verified": type(before) is int and type(after) is int
                                                  and after - before == receipt["gold"]}
        if intent.get("verified_ui") is True and (type(observed.get("gold_owned")) is not int
                                                   or observed["gold_owned"] != intent["gold_before"] + intent["gold"]):
            return None
        return {"application_id": receipt["id"], "gold": receipt["gold"], "gems_spent": receipt["gem_cost"]}

    job = observed.get("job")
    if not isinstance(job, dict) or job.get("id") != intent["queue_id"]:
        return None
    if kind in ("training", "heal") and intent.get("verified_ui") is True:
        remaining = job.get("remaining_seconds")
        if (observed.get("accepted_quote") is not True or not exact_job(job, "busy")
                or not name(job.get("job_id")) or job["job_id"] == intent["previous_job_id"]):
            return None
        if kind == "training":
            if type(job.get("quantity")) is not int or (job.get("troop"), job["quantity"]) != (intent["troop"], intent["quantity"]):
                return None
            if observed.get("native_training_notice") is True and remaining is None:
                return {"job_id": job["job_id"], "remaining_seconds": None, "source": "native Barracks acceptance",
                        "spend_source": "exact accepted draft", "wallet_delta_verified": False}
        if type(remaining) is not int or remaining < 0:
            return None
        if kind == "heal" and intent.get("native_treatment"):
            displayed = job.get("treatment_display_count")
            if type(displayed) is not int or displayed <= 0:
                return None
            return {"job_id": job["job_id"], "remaining_seconds": remaining,
                    "treatment_display_count": displayed, "troop_count_verified": intent["units"],
                    "spend_source": "exact accepted draft", "wallet_delta_verified": False}
        if kind == "heal" and (not count_map(job.get("selection")) or job["selection"] != intent["selection"]):
            return None
        return {"job_id": job["job_id"], "remaining_seconds": remaining,
                "spend_source": "exact accepted draft", "wallet_delta_verified": False}
    if (kind == "training" and name(job.get("job_id")) and type(job.get("quantity")) is int
            and count_map(job.get("spend"))):
        receipt = reconcile_training(intent, {**job, "observed_at": observed["observed_at"]})
        return {"job_id": receipt["observed_job_id"]} if receipt else None
    if kind == "heal":
        if (exact_job(job, "busy") and name(job.get("job_id")) and job["job_id"] != intent["previous_job_id"]
                and count_map(job.get("selection")) and job["selection"] == intent["selection"]
                and count_map(job.get("spend")) and job["spend"] == intent["spend"]):
            return {"job_id": job["job_id"]}
    if kind == "recall_speedup":
        applied = observed.get("applied")
        after = job.get("remaining_seconds")
        elapsed = observed["observed_at"] - intent["at"]
        if (job.get("job_id") != intent["job_id"] or job.get("destination") != intent["destination"]
                or observed.get("commander") != intent["commander"]
                or ("origin" in intent and job.get("origin") != intent["origin"])
                or not isinstance(applied, dict) or not name(applied.get("id"))
                or applied.get("job_id") != intent["job_id"]):
            return None
        if intent.get("payment") == "gems":
            if (job.get("state") == "arrived" and type(after) is int and after == 0
                    and applied.get("payment") == "gems" and type(applied.get("gem_cost")) is int
                    and applied["gem_cost"] == intent["gem_cost"]
                    and type(observed.get("gems_owned")) is int
                    and observed["gems_owned"] == intent["gems_before"] - intent["gem_cost"]):
                return {"application_id": applied["id"], "remaining_seconds": 0, "gems_spent": intent["gem_cost"]}
            return None
        if (exact_job(job, "returning") and after is None and elapsed <= 5
                and observed.get("native_item_notice") == applied.get("item") == intent["item"]
                and applied.get("seconds") == intent["item_seconds"]):
            return {"application_id": applied["id"], "remaining_seconds": None,
                    "source": "native item-use notice", "inventory_delta_verified": False}
        if ((exact_job(job, "returning") or (job.get("state") == "arrived" and after == 0))
                and applied.get("item") == intent["item"]
                and type(applied.get("seconds")) is int and applied["seconds"] == intent["item_seconds"]
                and type(observed.get("owned_speedups")) is int and observed["owned_speedups"] == intent["owned_before"] - 1
                and type(after) is int and 0 <= after < intent["remaining_before"] - elapsed):
            return {"application_id": applied["id"], "remaining_seconds": after}
    if kind == "owned_speedup":
        applied = observed.get("applied")
        if (isinstance(applied, dict) and name(applied.get("id")) and applied.get("job_id") == intent["job_id"]
                and applied.get("item") == intent["item"] and type(applied.get("seconds")) is int
                and applied["seconds"] == intent["item_seconds"]
                and type(observed.get("owned_speedups")) is int and observed["owned_speedups"] == intent["owned_before"] - 1):
            return {"application_id": applied["id"]}
    return None


def empty_totals():
    return {"refill_units": 0, "heal_units": 0, "heal_jobs_unknown_headcount": 0,
            "speedups": 0, "recall_speedups": 0, "recall_gems": 0,
            "trained": {}, "training_spend": {}, "heal_spend": {},
            "levy_claims": 0, "levy_gold": 0, "levy_gems": 0}


def add_counts(ledger, amounts):
    for key, count in amounts.items():
        ledger[key] = ledger.get(key, 0) + count


def valid_intent(value):
    if not isinstance(value, dict) or value.get("kind") not in KINDS:
        return False
    kind = value["kind"]
    native = kind == "refill" and value.get("native") is True
    required = {"commander", "capacity", "command_before", "troops_before", "max_gain"} if native else INTENT_FIELDS[kind]
    levy_entry = kind == "levy" and value.get("mode") == "entry"
    if levy_entry:
        required = {"queue_id", "claims_before", "gems_before", "gold_display_before"}
    if not (required <= value.keys() and name(value.get("session_id"))
            and type(value.get("at")) in (int, float) and isfinite(value["at"])
            and isinstance(value.get("binding"), list) and len(value["binding"]) == 3
            and name(value.get("revision"))):
        return False
    retry_at = value.get("receipt_retry_at", 0)
    misses = value.get("receipt_misses", 0)
    if (type(retry_at) not in (int, float) or not isfinite(retry_at) or retry_at < 0
            or type(misses) is not int or misses < 0):
        return False
    if levy_entry:
        return (value["queue_id"] == LEVY_QUEUE and type(value["claims_before"]) is int
                and value["claims_before"] > 0 and type(value["gems_before"]) is int
                and value["gems_before"] >= 0 and name(value["gold_display_before"]))
    if native:
        estimate = value["max_gain"]
        troops = value["troops_before"]
        formations = value.get("formations_before")
        return (name(value["commander"])
                and type(value["capacity"]) is int and value["capacity"] > 0
                and type(troops) is int
                and (troops > 0 or troops == 0 and type(formations) is int and formations > 0)
                and type(value["command_before"]) is int and 0 <= value["command_before"] < value["capacity"]
                and (estimate is None or type(estimate) is int and estimate >= 0))
    if kind == "refill" and (value.get("native_fort") is True or value.get("native_outfit") is True):
        if (not name(value["commander"]) or type(value["capacity"]) is not int or value["capacity"] <= 0
                or not all(count_map(value.get(key)) for key in ("army_before", "army_after", "allocation",
                                                                "stock_before", "removed_slots"))
                or not value["allocation"] or not all(value["allocation"].values())):
            return False
        if value.get("native_fort") is True:
            anchor = value.get("anchor")
            if (value.get("native_outfit") is True or not name(anchor) or not map_point(value.get("fort"))
                    or anchor not in value["army_before"] or anchor not in value["army_after"]
                    or anchor in value["removed_slots"]):
                return False
            if "stock_after" not in value:
                return True
        stock_after = value.get("stock_after")
        removed, added, stock_before = value["removed_slots"], value["allocation"], value["stock_before"]
        army_before, army_after = value["army_before"], value["army_after"]
        retained = {troop: count for troop, count in army_before.items() if troop not in removed}
        expected = {**retained, **{troop: retained.get(troop, 0) + count for troop, count in added.items()}}
        transferred = {troop for troop, count in removed.items() if count} | added.keys()
        return (count_map(stock_after) and removed.items() <= army_before.items() and not (removed.keys() & added.keys())
                and expected == army_after
                and transferred <= stock_after.keys() <= (removed.keys() | added.keys()) & stock_before.keys()
                and stock_after == {troop: stock_before[troop] + removed.get(troop, 0) - added.get(troop, 0)
                                    for troop in stock_after})
    if kind == "heal" and "native_treatment" in value:
        mode = value["native_treatment"]
        return (mode in ("all", "affordable") and value.get("verified_ui") is True
                and value["queue_id"] == "apothecary" and type(value["duration_seconds"]) is int
                and value["duration_seconds"] > 0 and count_map(value["spend"]) and set(value["spend"]) == {"grain"}
                and value["spend"]["grain"] > 0 and count_map(value["selection"])
                and value["units"] == (sum(value["selection"].values()) if value["selection"] else None)
                and (mode == "all" or type(value.get("unaffordable_full_grain")) is int
                     and value["unaffordable_full_grain"] > value["spend"]["grain"]))
    if value.get("verified_ui") is True and kind == "training":
        duration, stock, position = (value.get(key) for key in
                                      ("training_duration_seconds", "training_stock_before", "training_position"))
        return (type(duration) is int and duration > 0 and type(stock) is int and stock >= 0
                and isinstance(position, list) and len(position) == 2
                and all(type(n) in (int, float) and isfinite(n) for n in position))
    if value.get("verified_ui") is True and kind == "owned_speedup":
        remaining, units = value.get("remaining_before"), value.get("active_units")
        return (type(remaining) is int and type(value["item_seconds"]) is int
                and remaining > value["item_seconds"] > 0 and type(units) is int and units > 0)
    if kind == "recall_speedup":
        if (not map_point(value["destination"]) or type(value["remaining_before"]) is not int
                or value["remaining_before"] <= 0 or ("origin" in value and
                   (not map_point(value["origin"]) or value["origin"] == value["destination"]))):
            return False
        if value.get("payment") == "gems":
            return (type(value.get("gems_before")) is int and type(value.get("gem_cost")) is int
                    and 0 < value["gem_cost"] <= value["gems_before"])
        return (value.get("payment") is None and name(value.get("item"))
                and type(value.get("owned_before")) is int and value["owned_before"] > 0
                and type(value.get("item_seconds")) is int and value["item_seconds"] > 0)
    if kind == "levy":
        if (value["queue_id"] != LEVY_QUEUE or not name(value["offer_id"])
                or not all(type(value[key]) is int and value[key] > 0 for key in ("claims_before", "gold"))
                or type(value["gem_cost"]) is not int):
            return False
        wallet_verified = value.get("verified_ui") is True
        if value.get("native_offer") is True:
            if not name(value.get("gold_display_before")):
                return False
        elif wallet_verified and (type(value.get("gold_before")) is not int or value["gold_before"] < 0):
            return False
        if value["mode"] == "free":
            gems = value["gems_before"]
            # Load older records with no gem baseline without authorizing reconciliation.
            return value["gem_cost"] == 0 and (gems is None or type(gems) is int and gems >= 0)
        return (value["mode"] == "double" and type(value["gems_before"]) is int
                and value["gems_before"] >= value["gem_cost"] > 0)
    return True


def valid_session(value):
    if not isinstance(value, dict) or not isinstance(value.get("binding"), list) or len(value["binding"]) != 3:
        return False
    totals = value.get("totals")
    defaults = empty_totals()
    levy_counts = {"levy_claims", "levy_gold", "levy_gems"}
    required = defaults.keys() - levy_counts - {"recall_speedups", "recall_gems", "heal_jobs_unknown_headcount"}
    if not isinstance(totals, dict) or not required <= totals.keys() <= defaults.keys():
        return False
    if levy_counts & totals.keys() and not levy_counts <= totals.keys():
        return False
    return all((count_map(totals[key]) if isinstance(default, dict)
                else type(totals.get(key, 0)) is int and totals.get(key, 0) >= 0) for key, default in defaults.items())


def valid_schedule(value):
    return value is None or (
        isinstance(value, dict) and isinstance(value.get("binding"), list) and len(value["binding"]) == 3
        and name(value.get("session_id")) and name(value.get("revision")) and isinstance(value.get("entries"), dict)
        and all(kind in KINDS and isinstance(subjects, dict)
                and all(isinstance(subject, str) and isinstance(entry, dict) and name(entry.get("reason"))
                        and ("native_deadline" not in entry or type(entry["native_deadline"]) is bool)
                        and ("full_troops" not in entry or (kind == "refill" and bool(subject)
                             and type(entry["full_troops"]) is int and entry["full_troops"] > 0))
                        and type(entry.get("at")) in (int, float) and isfinite(entry["at"]) and entry["at"] >= 0
                        for subject, entry in subjects.items()) for kind, subjects in value["entries"].items())
    )


class MaintenanceFlow:
    """The supplied driver must provide a qualified observation and exact submit for each kind."""

    def __init__(self, path, binding, now):
        self.path, self.binding, self.now = path, binding, now
        self.data = read_object(path, {"pending": None, "receipts": [], "sessions": {}})
        self.data.setdefault("schedule", None)
        self.data.setdefault("unresolved", [])
        if (set(self.data) != {"pending", "receipts", "sessions", "schedule", "unresolved"}
                or not isinstance(self.data["unresolved"], list)
                or any(not valid_intent(row) or row["binding"] != self.binding for row in self.data["unresolved"])
                or not isinstance(self.data["receipts"], list)
                or not isinstance(self.data["sessions"], dict)
                or any(not valid_session(row) for row in self.data["sessions"].values())
                or any(not valid_intent(row) or not isinstance(row.get("proof"), dict) for row in self.data["receipts"])
                or not valid_schedule(self.data["schedule"])
                or (self.pending is not None and not valid_intent(self.pending))):
            raise ValueError("Invalid maintenance journal. Inspect it before restarting")

    @property
    def pending(self):
        return self.data["pending"]

    def totals(self, session_id):
        session = self.data["sessions"].get(session_id, {})
        if session and session.get("binding") != self.binding:
            raise ValueError("Maintenance session belongs to another emulator")
        return {**empty_totals(), **session.get("totals", {})}

    def save(self, data):
        data.setdefault("unresolved", self.data["unresolved"])
        atomic_json(self.path, data)
        self.data = data

    def unresolved_for(self, kind, subject, *, return_job=None):
        for intent in self.data["unresolved"]:
            pending_kind = intent["kind"]
            if kind in ("refill", "recall_speedup") and kind == pending_kind:
                if (normalized(intent["commander"]) == normalized(subject or "")
                        and (return_job is None or intent.get("job_id") == return_job)):
                    return intent
            elif kind in ("heal", "owned_speedup") and pending_kind in ("heal", "owned_speedup"):
                return intent
            elif kind == pending_kind and (kind != "training" or intent["queue_id"] == subject):
                return intent
        return None

    def open_levy_entry_once(self, plan, revision, proof, check_control, tap):
        """Reserve one uncertain Gold Levy entry across restart before the game receives it."""
        session = plan.get("session_id")
        settings = plan.get("levy", {})
        claims = self.totals(session)["levy_claims"]
        mode = required_levy_mode(settings, claims)
        free_authorized = mode == "free" or (mode is None and not settings.get("double_with_gems"))
        if (self.pending is not None or self.unresolved_for("levy", None) is not None
                or not name(session) or plan.get("paused") or not settings.get("enabled")
                or claims >= levy_limit(settings, "max_claims_per_session") or not free_authorized
                or not fresh(proof, self.now())):
            return False
        intent = {"kind": "levy", "mode": "entry", "queue_id": LEVY_QUEUE,
                  "session_id": session, "revision": revision, "binding": self.binding, "at": self.now(),
                  "claims_before": proof.get("claims_remaining"), "gems_before": proof.get("gems_owned"),
                  "gold_display_before": proof.get("gold_display")}
        if not valid_intent(intent):
            return False
        check_control()
        before = self.data
        self.save({**before, "unresolved": [*before["unresolved"], intent]})
        try:
            if not fresh(proof, self.now()):
                raise InputNotInvoked("Gold Levy city-entry evidence expired before input")
            tap()
        except InputNotInvoked:
            self.save(before)
            raise
        return True

    def confirm_levy_entry(self, observed):
        """Release an entry survey only when the unchanged native quote proves it did not claim."""
        entry = self.unresolved_for("levy", None)
        if (entry is None or entry.get("mode") != "entry" or entry["binding"] != self.binding
                or observed.get("native_offer") is not True
                or observed.get("claims_remaining") != entry["claims_before"]
                or observed.get("gems_owned") != entry["gems_before"]
                or observed.get("gold_display") != entry["gold_display_before"]):
            return False
        self.save({**self.data, "unresolved": [row for row in self.data["unresolved"] if row != entry]})
        return True

    def isolate_pending(self, *, minimum_misses=2):
        """Reserve the affected action while permitting independent maintenance."""
        intent = self.pending
        if (intent is None or intent["binding"] != self.binding or intent.get("receipt_misses", 0) < minimum_misses):
            return False
        self.save({**self.data, "pending": None, "unresolved": [*self.data["unresolved"], intent]})
        return True

    def budget_totals(self, session_id):
        totals = deepcopy(self.totals(session_id))
        for intent in self.data["unresolved"]:
            if intent["session_id"] != session_id:
                continue
            if intent["kind"] == "training":
                add_counts(totals["training_spend"], intent["spend"])
                add_counts(totals["trained"], {intent["troop"]: intent["quantity"]})
            elif intent["kind"] == "recall_speedup":
                if intent.get("payment") == "gems":
                    totals["recall_gems"] += intent["gem_cost"]
                else:
                    totals["recall_speedups"] += 1
            elif intent["kind"] == "refill":
                reserved = intent["max_gain"] if intent.get("native") else sum(intent["allocation"].values())
                if reserved is None:
                    totals["refill_quantity_unverified"] = True
                else:
                    totals["refill_units"] += reserved
        return totals

    def schedule(self, session, revision):
        scope = {"binding": self.binding, "session_id": session, "revision": revision}
        saved = self.data["schedule"] or {}
        if all(saved.get(key) == value for key, value in scope.items()):
            return saved
        entries = {}
        if saved.get("binding") == self.binding and saved.get("session_id") == session:
            now = self.now()
            for kind, subjects in saved["entries"].items():
                live = {subject: entry for subject, entry in subjects.items()
                        if entry.get("native_deadline") is True and entry["at"] > now}
                if live:
                    entries[kind] = live
        return {**scope, "entries": entries}

    def next_check(self, session, revision, kind, subject):
        return self.schedule(session, revision)["entries"].get(kind, {}).get(subject or "", {})

    def updated_schedule(self, session, revision, kind, subject, at, reason, *, native_deadline=False,
                         full_troops=None):
        schedule = deepcopy(self.schedule(session, revision))
        entry = {"at": at, "reason": reason}
        if native_deadline:
            entry["native_deadline"] = True
        if full_troops is not None:
            entry["full_troops"] = full_troops
        schedule["entries"].setdefault(kind, {})[subject or ""] = entry
        if kind == "owned_speedup" and reason == "maintenance verified":
            schedule["entries"].pop("heal", None)
        return schedule

    def invalidate_refill(self, session, revision, commander, *, reason="refill check required after sweep"):
        entry = self.next_check(session, revision, "refill", commander)
        if entry:
            schedule = self.updated_schedule(session, revision, "refill", commander, self.now(), reason)
            self.save({**self.data, "schedule": schedule})

    def note_army_count(self, session, revision, commander, count):
        if type(count) is not int:
            return
        entry = self.next_check(session, revision, "refill", commander)
        if "full_troops" in entry and entry["full_troops"] != count:
            self.invalidate_refill(session, revision, commander, reason="current army troop count changed")

    def note_wounds(self, session, revision, wounded):
        if type(wounded) is not int or wounded <= 0:
            return
        entry = self.next_check(session, revision, "heal", None)
        now = self.now()
        if entry.get("reason") == "no wounded troops displayed" and entry["at"] > now:
            schedule = self.updated_schedule(session, revision, "heal", None, now, "new wounds verified in battle")
            self.save({**self.data, "schedule": schedule})

    def deferred_check(self, kind, subject, observed, *, fallback=15):
        now = self.now()
        if not fresh(observed, now):
            return now + fallback, "preview unreadable or outside plan limits"
        job = observed.get("job")
        if (kind in ("training", "heal") and exact_job(job, "busy") and name(job.get("job_id"))
                and (subject is None or job["id"] == subject)):
            state, at = due_training_slot({**job, "observed_at": observed["observed_at"]}, now, ())
            if state == "wait" and at > now:
                return at, "verified job active"
        delay = observed.get("retry_seconds")
        reason = observed.get("reason")
        retry_at = observed.get("next_available_at") if kind == "levy" else None
        if type(retry_at) in (int, float) and isfinite(retry_at) and now < retry_at <= now + 7 * 86400:
            return retry_at, reason if name(reason) else "waiting for next verified Gold Levy window"
        if kind == "training" and observed.get("native_training_notice") is True:
            check_at = observed.get("next_training_check_at")
            if type(check_at) in (int, float) and isfinite(check_at):
                return max(now, check_at), "accepted Barracks draft awaiting a fresh queue check"
        if type(delay) is int and 1 <= delay <= 3600 and name(reason):
            return now + delay, reason
        return now + fallback, "preview unreadable or outside plan limits"

    def step(self, kind, plan, revision, driver, check_control, *, subject=None, roster=None):
        if self.pending is not None:
            return self.reconcile(driver)
        session = plan.get("session_id")
        if driver is None or kind not in driver.kinds or not name(session):
            return "adapter or session unavailable"
        return_job = (roster or {}).get("return_jobs", {}).get(subject) if kind == "recall_speedup" else None
        if self.unresolved_for(kind, subject, return_job=return_job) is not None:
            return "earlier submission for this action still needs an exact receipt"
        totals = self.budget_totals(session)
        levy = plan.get("levy", {})
        if kind == "levy":
            if not levy.get("enabled"):
                return "Gold Levy disabled"
            if totals["levy_claims"] >= levy_limit(levy, "max_claims_per_session"):
                reason = "Gold Levy session claim limit reached"
                schedule = self.updated_schedule(session, revision, kind, subject, self.now() + 3600, reason)
                self.save({**self.data, "schedule": schedule})
                return reason
        observed = driver.observe(kind, subject)
        details = (proposal(kind, plan, observed, totals, subject=subject, roster=roster)
                   if fresh(observed, self.now()) else None)
        if details is not None and return_job is not None and details["job_id"] != return_job:
            details = None
        if details is None:
            if kind != "refill" or subject is not None:
                fallback = getattr(driver, "unreadable_retry_seconds", 15)
                at, reason = self.deferred_check(kind, subject, observed, fallback=fallback)
                full_troops = self.observed_full_refill(plan, subject, observed) if kind == "refill" else None
                schedule = self.updated_schedule(session, revision, kind, subject, at, reason,
                                                 native_deadline=self.native_deadline(kind, observed, at),
                                                 full_troops=full_troops)
                if kind == "training" and isinstance(observed, dict):
                    self.schedule_training_snapshot(schedule, plan, subject, observed.get("queue_snapshot"))
                self.save({**self.data, "schedule": schedule})
                return reason
            return "preview unreadable or outside plan limits"
        check_control()
        if kind == "refill" and not details.get("native") and not details["allocation"]:
            commander = normalized(details["commander"])
            schedule = self.updated_schedule(session, revision, kind, commander, self.now() + 15, "army composition verified")
            self.save({**self.data, "schedule": schedule})
            return "army composition verified"
        intent = deepcopy({**details, "kind": kind, "binding": self.binding, "session_id": session,
                           "revision": revision, "at": self.now()})
        self.save({**self.data, "pending": intent})
        try:
            check_control()
            if not fresh(observed, self.now()):
                raise ControlChanged("Maintenance preview expired before submit")
        except ControlChanged:
            self.save({**self.data, "pending": None})
            raise
        try:
            driver.submit(kind, intent)
        except InputNotInvoked:
            # The shared input guard rejects before the device call. There is no job to reconcile.
            self.save({**self.data, "pending": None})
            raise
        return self.reconcile(driver)

    def observed_full_refill(self, plan, subject, observed):
        if (subject and native_refill_enabled(plan, subject) and fresh(observed, self.now())
                and observed.get("native") is True and observed.get("in_town") is True
                and name(commander := observed.get("commander")) and normalized(commander) == normalized(subject)
                and type(capacity := observed.get("capacity")) is int and capacity > 0
                and type(used := observed.get("command_used")) is int and used == capacity
                and type(count := observed.get("troop_count")) is int and count > 0):
            return count
        return None

    def schedule_training_snapshot(self, schedule, plan, subject, snapshot):
        now = self.now()
        if not fresh(snapshot, now) or not isinstance(running := snapshot.get("running_slots"), dict):
            return
        entries = schedule["entries"]["training"]
        for queue in plan.get("training", {}).get("queues", ()):
            job = running.get(queue)
            if queue != subject and isinstance(job, dict):
                remaining = job.get("remaining_seconds")
                if type(remaining) is int and remaining >= 0:
                    at = snapshot["observed_at"] + (remaining or 45)
                    if at > now:
                        entries[queue] = {"at": at, "reason": "verified job active", "native_deadline": True}

    def reconcile(self, driver):
        intent = self.pending
        if intent is None:
            return "idle"
        kind = intent["kind"]
        if intent["binding"] != self.binding or driver is None or kind not in driver.kinds:
            return "pending maintenance needs its qualified adapter and emulator"
        subject = (normalized(intent["commander"]) if kind in ("refill", "recall_speedup") else intent["queue_id"] if kind == "training" else None)
        observe_receipt = getattr(driver, "observe_receipt", None)
        observed = observe_receipt(kind, intent) if observe_receipt else driver.observe(kind, subject)
        proof = confirmation(intent, observed) if fresh(observed, self.now()) else None
        if proof is None:
            self.defer_pending_receipt()
            if kind == "recall_speedup" and getattr(driver, "recall_receipt_is_transient", False) is True:
                self.isolate_pending(minimum_misses=1)
            return "pending maintenance has no exact receipt"
        at, _ = self.deferred_check(kind, subject, observed)
        post_speedup = None
        if kind == "owned_speedup" and intent.get("verified_ui") is True:
            treatment_at, reason = self.deferred_check("heal", None, observed)
            post_speedup = {"at": treatment_at, "reason": reason}
            if self.native_deadline("heal", observed, treatment_at):
                post_speedup["native_deadline"] = True
        return self.record_receipt(intent, proof, observed["observed_at"], subject, at, post_speedup,
                                   native_deadline=self.native_deadline(kind, observed, at))

    def native_deadline(self, kind, observed, at):
        if not fresh(observed, self.now()) or at <= self.now():
            return False
        if kind == "levy":
            return observed.get("next_available_at") == at
        job = observed.get("job")
        return (kind in ("heal", "training") and exact_job(job, "busy") and name(job.get("job_id"))
                and type(job.get("remaining_seconds")) is int)

    def defer_pending_receipt(self):
        intent = self.pending
        misses = intent.get("receipt_misses", 0)
        delay = (45, 120, 300, 600)[min(misses, 3)]
        self.save({**self.data, "pending": {**intent, "receipt_misses": misses + 1,
                                           "receipt_retry_at": self.now() + delay}})

    def reconcile_isolated_receipt(self, intent, observed, *, evidence_id):
        """Apply receipt evidence already bound to the original action by an offline replay."""
        if self.data["unresolved"].count(intent) != 1 or intent["binding"] != self.binding or not name(evidence_id):
            return "no matching isolated maintenance intent"
        at = observed.get("observed_at") if isinstance(observed, dict) else None
        if type(at) not in (int, float) or not isfinite(at) or not intent["at"] <= at <= self.now():
            return "retained maintenance observation time could not be verified"
        proof = confirmation(intent, observed)
        if proof is None:
            return "isolated maintenance has no exact receipt"
        return self.record_receipt(intent, {**proof, "retained_evidence_id": evidence_id}, at, None, None,
                                   isolated=True)

    def record_receipt(self, intent, proof, verified_at, subject, next_check, post_speedup=None, *,
                       native_deadline=False, isolated=False):
        source = self.data["unresolved"] if isolated else [self.pending]
        if intent not in source or intent["binding"] != self.binding:
            return "pending maintenance changed before receipt could be recorded"
        kind = intent["kind"]
        session = intent["session_id"]
        identity = "application_id" if kind in ("owned_speedup", "recall_speedup", "levy") else "job_id"
        if kind != "refill" and any(row.get("kind") == kind and row.get("binding") == self.binding
                                    and row.get("queue_id") == intent["queue_id"]
                                    and row["proof"].get(identity) == proof[identity] for row in self.data["receipts"]):
            return "pending maintenance receipt was already recorded"
        totals = deepcopy(self.totals(session))
        if kind == "refill":
            totals["refill_units"] += proof["troops_added"] if intent.get("native") else sum(intent["allocation"].values())
        elif kind == "training":
            add_counts(totals["trained"], {intent["troop"]: intent["quantity"]})
            add_counts(totals["training_spend"], intent["spend"])
        elif kind == "heal":
            if intent["units"] is None:
                totals["heal_jobs_unknown_headcount"] += 1
            else:
                totals["heal_units"] += intent["units"]
            add_counts(totals["heal_spend"], intent["spend"])
        elif kind == "recall_speedup":
            if intent.get("payment") == "gems":
                totals["recall_gems"] += proof["gems_spent"]
            else:
                totals["recall_speedups"] += 1
        elif kind == "levy":
            totals["levy_claims"] += 1
            totals["levy_gold"] += proof["gold"]
            totals["levy_gems"] += proof["gems_spent"]
        else:
            totals["speedups"] += 1
        receipt = {**intent, "proof": proof, "verified_at": verified_at}
        schedule = self.data["schedule"] if isolated else self.updated_schedule(
            session, intent["revision"], kind, subject, next_check, "maintenance verified", native_deadline=native_deadline,
            full_troops=proof["troop_count"] if kind == "refill" and intent.get("native") and proof.get("full") else None)
        if post_speedup is not None:
            schedule["entries"]["heal"] = {"": post_speedup}
        remaining = [row for row in self.data["unresolved"] if not isolated or row != intent]
        self.save({"pending": self.pending if isolated else None,
                   "unresolved": remaining, "receipts": [*self.data["receipts"], receipt][-100:],
                   "sessions": {**self.data["sessions"], session: {"binding": self.binding, "totals": totals}},
                   "schedule": schedule})
        return "maintenance verified"
