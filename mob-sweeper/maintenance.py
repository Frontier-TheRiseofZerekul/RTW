"""Deterministic troop, healing and training planners. No game input."""
from array import array
from collections import deque
from decimal import Decimal
from math import isfinite

from control import fields, integer, text
from policy import counts, enabled, normalized, troop_counts, troop_key
from troop_ratios import RATIO_BASES, allocate_ratio, ratio_shares


TRAINING_POSITIONS = ("upper_left", "upper_right", "lower_left", "lower_right")
TROOP_FIELDS = {"include", "exclude", "manual", "auto_fill", "ratios", "ratio_basis", "reserves", "global_reserve"}


def troop_policy(raw, *, partial=False):
    fields(raw, TROOP_FIELDS, "troops")
    names = {}
    for key in ("include", "exclude"):
        collection = raw.get(key, [])
        if not isinstance(collection, list):
            raise ValueError(f"troops.{key} must be an array")
        for name in collection:
            text(name, f"troops.{key}")
        names[key] = {troop_key(name) for name in collection}
        if len(names[key]) != len(collection):
            raise ValueError(f"troops.{key} repeats a troop type")
    enabled(raw.get("auto_fill", False), "troops.auto_fill")
    for key in ("manual", "reserves"):
        troop_counts(raw.get(key, {}), f"troops.{key}")
    if names["include"] & names["exclude"]:
        raise ValueError("included and excluded troop types overlap")
    manual = raw.get("manual", {})
    if any(troop_key(name) in names["exclude"] for name in manual):
        raise ValueError("manual allocation uses an excluded troop")
    if any(count == 0 and troop_key(name) in names["include"] for name, count in manual.items()):
        raise ValueError("required troops must have a positive allocation")
    integer(raw.get("global_reserve", 0), 0, 1_000_000_000, "troops.global_reserve")
    shares = ratio_shares(raw.get("ratios", {}))
    if raw.get("ratio_basis", "headcount") not in RATIO_BASES:
        raise ValueError("troops.ratio_basis must be headcount or command")
    if not shares and "ratio_basis" in raw and not partial:
        raise ValueError("troops.ratio_basis requires ratios")
    if shares:
        if manual or raw.get("auto_fill"):
            raise ValueError("troop ratios cannot be combined with manual quantities or auto_fill")
        if names["exclude"] & shares.keys() or names["include"] - shares.keys():
            raise ValueError("troop ratios must contain every required type and no excluded type")
    return shares


def troop_override(base, override):
    merged = {**base, **override}
    for key in ("include", "exclude"):
        combined = {troop_key(name): name for name in (*base.get(key, []), *override.get(key, []))}
        merged[key] = list(combined.values())
    reserves = troop_counts(base.get("reserves", {}), "troops.reserves")
    for name, count in troop_counts(override.get("reserves", {}), "troop override reserves").items():
        reserves[name] = max(count, reserves.get(name, 0))
    merged["reserves"] = reserves
    use_new_ratios = bool(override.get("ratios"))
    merged["manual"] = {**troop_counts({} if use_new_ratios else base.get("manual", {}), "troops.manual"),
                        **troop_counts(override.get("manual", {}), "troop override manual")}
    if use_new_ratios:
        merged["auto_fill"] = override.get("auto_fill", False)
    if "ratios" in override and not override["ratios"] and "ratio_basis" not in override:
        merged.pop("ratio_basis", None)
    merged["global_reserve"] = max(base.get("global_reserve", 0), override.get("global_reserve", 0))
    troop_policy(merged)
    return merged


def validate_maintenance(plan):
    troops = plan.get("troops", {})
    fields(troops, {*TROOP_FIELDS, "commanders"}, "troops")
    base = {key: value for key, value in troops.items() if key != "commanders"}
    troop_policy(base)
    overrides = troops.get("commanders", {})
    if not isinstance(overrides, dict):
        raise ValueError("troops.commanders must be an object")
    if len({normalized(name) for name in overrides}) != len(overrides):
        raise ValueError("troops.commanders repeats a commander")
    for name, override in overrides.items():
        text(name, "commander")
        fields(override, TROOP_FIELDS, name)
        troop_policy(override, partial=True)
        troop_override(base, override)

    recall = plan.get("recall_speedups", {})
    fields(recall, {"enabled", "instant", "gems_enabled", "max_gems_per_session",
                    "min_remaining_seconds", "max_item_seconds", "priorities",
                    "keep_items", "max_items_per_session", "commanders"}, "recall_speedups")
    validate_recall_rules({key: value for key, value in recall.items() if key != "commanders"})
    overrides = recall.get("commanders", {})
    if not isinstance(overrides, dict):
        raise ValueError("recall_speedups.commanders must be an object")
    for commander, rules in overrides.items():
        text(commander, "recall commander")
        validate_recall_rules(rules, override=True)
    if len({normalized(commander) for commander in overrides}) != len(overrides):
        raise ValueError("recall_speedups.commanders repeats a commander")
    if recall.get("enabled"):
        text(plan.get("session_id"), "recall speedups require a session_id")

    training = plan.get("training", {})
    fields(training, {"enabled", "include", "exclude", "quantities", "auto_fill", "priorities", "queues",
                      "unit_reserves", "resource_reserves", "max_spend", "max_units"}, "training")
    enabled(training.get("enabled", False), "training.enabled")
    troop_policy({key: training[key] for key in ("include", "exclude", "auto_fill") if key in training}
                 | {"manual": training.get("quantities", {})})
    for key in ("quantities", "unit_reserves", "resource_reserves", "max_spend"):
        counts(training.get(key, {}), f"training.{key}")
    for key in ("include", "exclude", "quantities", "unit_reserves"):
        values = training.get(key, [])
        if len({troop_key(value) for value in values}) != len(values):
            raise ValueError(f"training.{key} repeats a troop type")
    if ({troop_key(value) for value in training.get("include", [])}
            & {troop_key(value) for value in training.get("exclude", [])}):
        raise ValueError("training includes and excludes the same troop type")
    queues = training.get("queues", [])
    priorities = training.get("priorities", [])
    for key, values in (("queues", queues), ("priorities", priorities)):
        if not isinstance(values, list):
            raise ValueError(f"training.{key} must be an array")
        for value in values:
            text(value, f"training.{key}")
        unique = {troop_key(value) if key == "priorities" else value for value in values}
        if len(unique) != len(values):
            raise ValueError(f"training.{key} repeats a name")
    if training.get("max_units") is not None:
        integer(training["max_units"], 0, 1_000_000, "training.max_units")
    if training.get("enabled"):
        text(plan.get("session_id"), "training requires a session_id")
        if any(queue not in TRAINING_POSITIONS for queue in queues):
            raise ValueError("training.queues must use these Barracks positions: " + ", ".join(TRAINING_POSITIONS))
        if not queues:
            raise ValueError("training needs designated queues")

    levy = plan.get("levy", {})
    budgets = ("max_gems_per_claim", "max_gems_per_session", "gem_reserve")
    fields(levy, {"enabled", "double_with_gems", "claim_sequence", "require_double",
                  "max_claims_per_session", *budgets}, "levy")
    for key in ("enabled", "double_with_gems", "require_double"):
        enabled(levy.get(key, False), f"levy.{key}")
    sequence = levy.get("claim_sequence", [])
    if not isinstance(sequence, list) or any(mode not in ("free", "double") for mode in sequence):
        raise ValueError("levy.claim_sequence must be an array of free or double modes")
    if sequence and not levy.get("enabled"):
        raise ValueError("a levy claim sequence requires automatic levying")
    if (levy.get("require_double") or "double" in sequence) and not levy.get("double_with_gems"):
        raise ValueError("required doubled levies need levy.double_with_gems")
    for key in budgets:
        if levy.get(key) is not None:
            integer(levy[key], 0, 1_000_000_000, f"levy.{key}")
    if levy.get("max_claims_per_session") is not None:
        integer(levy["max_claims_per_session"], 1, 1_000_000, "levy.max_claims_per_session")
    if levy.get("enabled"):
        text(plan.get("session_id"), "automatic levying requires a session_id")
    if levy.get("double_with_gems") and not levy.get("enabled"):
        raise ValueError("levy doubling requires automatic levying")


def levy_limit(settings, key):
    cap = settings.get(key)
    return float("inf") if cap is None else cap


def required_levy_mode(settings, verified_claims):
    sequence = settings.get("claim_sequence", [])
    if verified_claims < len(sequence):
        return sequence[verified_claims]
    return "double" if settings.get("require_double") else None


def choose_levy(settings, observed, totals):
    """Choose a confirmed gold levy offer within the session's authorized limits."""
    claims = totals["levy_claims"]
    if not settings.get("enabled") or claims >= levy_limit(settings, "max_claims_per_session"):
        return None
    required_mode = required_levy_mode(settings, claims)
    free = observed.get("free_gold")
    available = observed.get("claims_remaining")
    offer = observed.get("offer_id")
    if (type(free) is not int or free <= 0 or type(available) is not int or available <= 0
            or not isinstance(offer, str) or not offer.strip() or observed.get("free_cost_gems") != 0
            or type(observed.get("free_cost_gems")) is not int):
        return None
    cost, owned, gold = (observed.get(key) for key in ("double_cost_gems", "gems_owned", "double_gold"))
    if type(owned) is not int or owned < 0:
        return None
    if (required_mode != "free" and settings.get("double_with_gems") and type(cost) is int and cost > 0
            and type(gold) is int and gold > 0
            and cost <= levy_limit(settings, "max_gems_per_claim")
            and totals["levy_gems"] + cost <= levy_limit(settings, "max_gems_per_session")
            and owned - cost >= (settings.get("gem_reserve") or 0)):
        return {"offer_id": offer, "claims_before": available, "mode": "double",
                "gold": gold, "gem_cost": cost, "gems_before": owned}
    if required_mode == "double":
        return None
    return {"offer_id": offer, "claims_before": available, "mode": "free",
            "gold": free, "gem_cost": 0, "gems_before": owned}


def validate_recall_rules(rules, override=False):
    allowed = {"enabled", "instant", "gems_enabled", "min_remaining_seconds", "max_item_seconds", "priorities", "keep_items"}
    fields(rules, allowed if override else {*allowed, "max_items_per_session", "max_gems_per_session"}, "recall speedups")
    enabled(rules.get("enabled", False), "recall speedups.enabled")
    for key in ("instant", "gems_enabled"):
        if key in rules:
            enabled(rules[key], f"recall speedups.{key}")
    for key in ("min_remaining_seconds", "max_item_seconds"):
        if key in rules:
            integer(rules[key], 1, 604800, key)
    integer(rules.get("keep_items", 0), 0, 100000, "keep_items")
    for key in ("max_items_per_session", "max_gems_per_session"):
        if rules.get(key) is not None and (type(rules[key]) is not int or rules[key] < 0):
            raise ValueError(f"recall speedups.{key} must be a nonnegative integer or null")
    priorities = rules.get("priorities", [])
    if not isinstance(priorities, list):
        raise ValueError("recall speedup priorities must be a list of owned item names")
    for label in priorities:
        text(label, "recall speedup item")
    if len({normalized(label) for label in priorities}) != len(priorities):
        raise ValueError("recall speedup priorities repeat an item")


def recall_rules(config, commander):
    override = next((row for name, row in config.get("commanders", {}).items()
                     if normalized(name) == normalized(commander)), {})
    base_priorities = config.get("priorities", [])
    allowed = {normalized(name) for name in base_priorities}
    priorities = [name for name in override.get("priorities", base_priorities)
                  if not allowed or normalized(name) in allowed]
    instant = override.get("instant", config.get("instant", "min_remaining_seconds" not in config
                                                 and "min_remaining_seconds" not in override))
    return {"enabled": override.get("enabled", True), "priorities": priorities, "instant": instant,
            "gems_enabled": config.get("gems_enabled", False) and override.get("gems_enabled", True),
            "restrict_items": bool(base_priorities or override.get("priorities")),
            "min_remaining_seconds": (1 if instant else max(config.get("min_remaining_seconds", 1),
                                                              override.get("min_remaining_seconds", 1))),
            "max_item_seconds": min(config.get("max_item_seconds", 604800), override.get("max_item_seconds", 604800)),
            "keep_items": max(config.get("keep_items", 0), override.get("keep_items", 0))}


def choose_owned_recall_item(rules, inventory, remaining_seconds):
    """Choose an exact observed, useful item without spending the protected reserve."""
    if (not rules["enabled"] or type(remaining_seconds) is not int
            or remaining_seconds < rules["min_remaining_seconds"] or not isinstance(inventory, dict)):
        return None
    eligible = {}
    if len({normalized(item) for item in inventory}) != len(inventory):
        return None
    for item, entry in inventory.items():
        if isinstance(entry, dict):
            count, seconds = entry.get("count"), entry.get("seconds")
            if (type(count) is int and count > rules["keep_items"]
                    and type(seconds) is int and 0 < seconds <= rules["max_item_seconds"]):
                eligible[normalized(item)] = (item, count, seconds)
    if rules.get("restrict_items", bool(rules["priorities"])):
        return next((eligible[key] for item in rules["priorities"] if (key := normalized(item)) in eligible), None)
    return min(eligible.values(), key=lambda item: (item[2] < remaining_seconds,
                                                   abs(remaining_seconds - item[2]), normalized(item[0])),
               default=None)


def allocate_troops(policy, capacity, army, stock, command_cost, eligible, refill_remaining, *, allow_partial=False):
    """Plan increments using verified inventory, capacity, and an exact refill budget."""
    shares = troop_policy(policy)
    integer(capacity, 1, 100_000, "verified army command capacity")
    integer(refill_remaining, 0, 1_000_000, "remaining refill budget")
    army = troop_counts(army, "current army")
    stock = troop_counts(stock, "stock")
    command_cost = troop_counts(command_cost, "command cost")
    eligible = {troop_key(name) for name in eligible}
    include, exclude = ({troop_key(name) for name in policy.get(key, [])} for key in ("include", "exclude"))
    if exclude & {name for name, number in army.items() if number}:
        raise ValueError("existing army contains an excluded troop; no automatic replacement")
    floors = troop_counts(policy.get("reserves", {}), "troop reserves")
    available = {name: max(0, count - floors.get(name, 0)) for name, count in stock.items()
                 if name in eligible and name not in exclude and command_cost.get(name, 0) > 0}
    if any(name not in command_cost or command_cost[name] <= 0 for name, count in army.items() if count):
        raise ValueError("unverified command cost for existing troops")
    left = capacity - sum(count * command_cost.get(name, 0) for name, count in army.items())
    budget = min(refill_remaining, max(0, sum(stock.values()) - policy.get("global_reserve", 0)))
    if shares:
        return allocate_ratio(shares, policy.get("ratio_basis", "headcount"), capacity, army,
                              available, command_cost, budget)
    manual = troop_counts(policy.get("manual", {}), "manual troop allocation")
    target = dict(manual)
    for name in include:
        target[name] = max(1, target.get(name, 0))
    increments = {}
    for name, count in target.items():
        add = count - army.get(name, 0)
        if add < 0 and name in manual:
            raise ValueError("manual allocation would remove existing troops")
        if add <= 0:
            continue
        if add > available.get(name, 0):
            raise ValueError(f"required stock or eligibility is unavailable for {name}")
        increments[name] = add
        available[name] -= add
        left -= add * command_cost[name]
        budget -= add
    if left < 0 or budget < 0:
        raise ValueError("manual allocations exceed verified command, stock or budget")
    if not policy.get("auto_fill") or not left:
        return increments

    candidates = {name: min(amount, budget, left // command_cost[name]) for name, amount in available.items()
                  if name not in manual and amount and budget and command_cost[name] <= left}
    if len(candidates) == 1:
        name, available_units = next(iter(candidates.items()))
        needed, remainder = divmod(left, command_cost[name])
        if not remainder and needed <= available_units:
            increments[name] = increments.get(name, 0) + needed
            return increments
        if allow_partial:
            increments[name] = increments.get(name, 0) + available_units
            return increments
    if len(candidates) <= 1:
        if allow_partial:
            return increments
        raise ValueError("eligible reserve troops cannot fill the exact remaining capacity")

    # Within each command-cost residue, keep the best prior state in the window
    # that can be reached without exceeding this troop's available quantity.
    unreachable = budget + 1
    best = [0]
    steps = []
    for name, amount in sorted(candidates.items()):
        cost = command_cost[name]
        previous_limit = len(best) - 1
        limit = min(left, previous_limit + amount * cost)
        updated = [unreachable] * (limit + 1)
        chosen = array("I", [0]) * (limit + 1)
        for residue in range(min(cost, limit + 1)):
            options = deque()
            for units, slot in enumerate(range(residue, limit + 1, cost)):
                while options and options[0][0] < units - amount:
                    options.popleft()
                if slot <= previous_limit and best[slot] < unreachable:
                    score = best[slot] - units
                    while options and options[-1][1] >= score:
                        options.pop()
                    options.append((units, score))
                if options and (total := units + options[0][1]) < unreachable:
                    updated[slot] = total
                    chosen[slot] = units - options[0][0]
        best = updated
        steps.append((name, cost, chosen))
    if allow_partial:
        left = next(index for index in range(len(best) - 1, -1, -1) if best[index] < unreachable)
    elif left >= len(best) or best[left] == unreachable:
        raise ValueError("eligible reserve troops cannot fill the exact remaining capacity")
    for name, cost, chosen in reversed(steps):
        taken = chosen[left]
        if taken:
            increments[name] = increments.get(name, 0) + taken
            left -= taken * cost
    return increments


def required_troop_types(policy):
    return ({troop_key(troop) for troop in policy.get("include", ())}
            | {troop_key(troop) for troop, count in policy.get("manual", {}).items() if count}
            | {troop_key(troop) for troop in policy.get("ratios", {})})


def formation_reserve_choices(policy, stock, eligible):
    """Usable counts from the exact, named reserve rows already observed."""
    stock = troop_counts(stock, "formation reserves")
    manual = troop_counts(policy.get("manual", {}), "manual troop allocation")
    floors = troop_counts(policy.get("reserves", {}), "troop reserve floors")
    allowed = {troop_key(troop) for troop in eligible} - {troop_key(troop) for troop in policy.get("exclude", ())}
    if not policy.get("auto_fill"):
        allowed &= required_troop_types(policy)
    return {troop: count - floors.get(troop, 0) for troop, count in stock.items()
            if troop in allowed and manual.get(troop) != 0 and count > floors.get(troop, 0)}


def formation_replacement_options(policy, original, stock, eligible, slots, *, at_fort=False):
    """Pick retained slots and alternative reserves without estimating a native quantity."""
    original = troop_counts(original, "current formation")
    stock = troop_counts(stock, "formation reserves")
    troop_policy(policy)
    integer(slots, max(1, len(original)), 1_000_000, "observed formation slots")
    manual = troop_counts(policy.get("manual", {}), "manual troop allocation")
    floors = troop_counts(policy.get("reserves", {}), "troop reserve floors")
    excluded = {troop_key(troop) for troop in policy.get("exclude", ())}
    required = required_troop_types(policy)
    depleted = {troop for troop in original.keys() & stock.keys() if stock[troop] <= floors.get(troop, 0)}
    prohibited = excluded | {troop for troop, count in manual.items() if count == 0}
    retained = {troop: count for troop, count in original.items()
                if troop not in prohibited and (troop not in depleted or troop in required)}
    anchor = None
    if at_fort:
        anchors = set(retained) or {troop for troop, count in original.items() if troop not in prohibited or count == 0}
        if not anchors:
            raise ValueError("no original fort slot satisfies the troop policy")
        anchor = min(anchors, key=lambda troop: (troop not in required, troop in depleted, original[troop] != 0, troop))
        retained[anchor] = original[anchor]
    overflow = len(retained.keys() | required) - slots
    if overflow > 0:
        known_returns = stock.keys() | {troop for troop, count in retained.items() if count == 0}
        replaceable = sorted((retained.keys() & known_returns) - required - {anchor},
                             key=lambda troop: (retained[troop], troop))
        if len(replaceable) < overflow:
            raise ValueError("configured troop types exceed the observed formation slots")
        for troop in replaceable[:overflow]:
            del retained[troop]
    available = formation_reserve_choices(policy, stock, eligible)
    if any(retained.get(troop, 0) + available.get(troop, 0) < manual.get(troop, 1) for troop in required):
        raise ValueError("required stock or eligibility is unavailable for the replacement")
    if not available:
        return {"anchor": anchor, "retained": original, "remove": {}, "available": available}
    removed = {troop: count for troop, count in original.items() if troop not in retained}
    if {troop for troop, count in removed.items() if count} - stock.keys():
        raise ValueError("unverified reserve counts for troops to be removed")
    return {"anchor": anchor, "retained": retained, "remove": removed, "available": available}


def fort_reinforcement_plan(policy, capacity, original, stock, costs, eligible, unit_limit, slots):
    """Build an advisory allocation for the native fort draft."""
    choices = formation_replacement_options(policy, original, stock, eligible, slots, at_fort=True)
    anchor, retained, removable = (choices[key] for key in ("anchor", "retained", "remove"))
    costs = troop_counts(costs, "fort command costs")
    available = {troop: number for troop, number in choices["available"].items() if costs.get(troop, 0) > 0}
    required = required_troop_types(policy)
    candidates = retained.keys() | required
    optional = sorted(available.keys() - candidates, key=lambda troop: (-available[troop] * costs[troop], troop))
    open_slots = slots - len(candidates)
    candidates.update(optional[:open_slots])
    remaining = min(capacity, sum(available.values())) if unit_limit is None else min(capacity, unit_limit)
    eligible = {troop_key(troop) for troop in eligible}
    allocation = allocate_troops(policy, capacity, retained, stock, costs, eligible & candidates,
                                 remaining, allow_partial=True)
    if not allocation:
        return {"anchor": anchor, "remove": {}, "allocation": {}, "formation": troop_counts(original, "formation")}
    final = {**retained, **{troop: retained.get(troop, 0) + amount for troop, amount in allocation.items()}}
    return {"anchor": anchor, "remove": removable, "allocation": allocation, "formation": final}


def due_training_slot(queue, now, pending_ids):
    """Schedule from a timer, but require a fresh authoritative free-slot read."""
    if queue["id"] in pending_ids:
        return "reconcile", None
    state = queue.get("state")
    if state == "busy":
        remaining = queue.get("remaining_seconds")
        observed_at = queue.get("observed_at", now)
        if (type(remaining) is int and remaining > 0 and type(observed_at) in (int, float)
                and isfinite(observed_at) and observed_at <= now < observed_at + remaining):
            return "wait", observed_at + remaining
        return "refresh", now
    if state == "free" and queue.get("observed_at") == now:
        return "can_plan", None
    return "refresh", now


def training_units_remaining(config, trained):
    limit = config.get("max_units")
    return None if limit is None else max(0, limit - sum(trained.values()))


def training_resource_available(config, resource, resources, spent):
    if resource not in resources:
        return 0
    available = resources[resource] - config.get("resource_reserves", {}).get(resource, 0)
    limit = config.get("max_spend", {}).get(resource)
    return available if limit is None else min(available, limit - spent.get(resource, 0))


def choose_training(config, stock, resources, spent, trained, demand, recipes, *, minimum_batches=None):
    """Return a batch only when costs and reserves for every resource are known."""
    minimum_batches = minimum_batches or {}
    excluded = {troop_key(name) for name in config.get("exclude", [])}
    declared = config.get("quantities", {})
    included = {troop_key(name) for name in config.get("include", [])}
    allowed = list(dict.fromkeys([*config.get("priorities", []), *declared, *sorted(demand)]))
    remaining = training_units_remaining(config, trained)
    for name in allowed:
        key = troop_key(name)
        if key in excluded or (included and key not in included) or name not in recipes or name not in stock:
            continue
        need = declared.get(name)
        if need is None and config.get("auto_fill"):
            need = max(0, demand.get(name, 0) + config.get("unit_reserves", {}).get(name, 0) - stock[name])
        if type(need) is not int or need <= 0:
            continue
        quantity = need if remaining is None else min(need, remaining)
        cost = recipes[name]
        if not cost or any(type(amount) is not int or amount <= 0 for amount in cost.values()):
            continue
        for resource, amount in cost.items():
            available = training_resource_available(config, resource, resources, spent)
            quantity = min(quantity, max(0, available // amount))
        if quantity >= minimum_batches.get(name, 1):
            return {"troop": name, "quantity": quantity, "spend": {key: quantity * value for key, value in cost.items()}}
    return None


def apothecary_due(config, used, capacity):
    if (not config.get("enabled") or type(used) not in (int, float) or not isfinite(used)
            or type(capacity) is not int or not 0 <= used <= capacity or not capacity):
        return False
    return Decimal(str(used)) * 100 >= capacity * config["threshold_percent"]


def eligible_treatment(config, name):
    key = troop_key(name)
    includes = {troop_key(troop) for troop in config.get("include", [])}
    excludes = {troop_key(troop) for troop in config.get("exclude", [])}
    prefix = key.rstrip(".…")
    truncated = prefix != key
    if key in excludes or (truncated and any(troop.startswith(prefix) for troop in excludes)):
        return False
    return not includes or key in includes


def treatment_grain_budget(config, balance, spent):
    """Return spendable grain from the verified wallet, honoring any configured cap."""
    cap = config.get("max_resource_spend", {}).get("grain")
    if type(balance) is not int:
        return None
    available = balance - config.get("reserves", {}).get("grain", 0)
    return max(0, available if cap is None else min(available, cap - spent.get("grain", 0)))


def choose_healing(config, observation, spent, used_speedups):
    """Plan healing and owned speedups only with an exact verified observation."""
    if not apothecary_due(config, observation.get("used"), observation.get("capacity")):
        return None
    if observation.get("job_pending"):
        return None
    if observation.get("job_active"):
        settings = config.get("speedups", {})
        owned = observation.get("owned_speedups")
        remaining = observation.get("remaining_seconds")
        if (settings.get("enabled") and type(owned) is int and owned > settings["keep_items"]
                and type(remaining) is int and remaining > 0 and used_speedups < settings["max_items_per_session"]):
            return {"action": "owned_speedup", "items": 1}
        return None
    costs = observation.get("heal_cost")
    amount = observation.get("heal_units")
    resources = observation.get("resources", {})
    if not costs or type(amount) is not int or amount <= 0:
        return None
    for key, cost in costs.items():
        cap = config.get("max_resource_spend", {}).get(key)
        if (type(cost) is not int or cost < 0 or type(resources.get(key)) is not int
                or resources[key] - cost < config.get("reserves", {}).get(key, 0)
                or (cap is not None and spent.get(key, 0) + cost > cap)):
            return None
    return {"action": "heal", "units": amount, "spend": costs}


def reconcile_training(intent, observation):
    """A busy queue alone does not prove the proposed batch was started."""
    if (observation.get("id") == intent["queue_id"] and observation.get("state") == "busy"
            and observation.get("job_id") and observation["job_id"] != intent.get("previous_job_id")
            and observation.get("troop") == intent["troop"] and observation.get("quantity") == intent["quantity"]
            and observation.get("spend") == intent["spend"] and observation.get("observed_at", 0) >= intent["at"]):
        return {**intent, "observed_job_id": observation["job_id"], "verified_at": observation["observed_at"]}
    return None
