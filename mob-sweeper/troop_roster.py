"""Read-only roster information for a commander-specific troop chooser."""
from math import isfinite

from maintenance import allocate_troops, troop_override
from policy import normalized, troop_counts, troop_key
from troop_ratios import ratio_mix_details


def _display_counts(values, field):
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError(f"observed {field} must be an object")
    checked = troop_counts({name: 0 if count is None else count for name, count in values.items()},
                           f"observed {field}")
    unknown = {troop_key(name) for name, count in values.items() if count is None}
    return values, {name: count for name, count in checked.items() if name not in unknown}


def troop_roster_view(plan, observed, commander, desired, *, now, refill_remaining=None):
    """Project final manual or ratio counts from an observed roster without input.

    Missing entries stay unknown unless a complete army observation proves zero.
    Stock, command cost and capacity must each originate from that observation.
    """
    view = {"commander": commander, "status": "unavailable", "observed_at": None, "rows": [],
            "complete_roster": False,
            "capacity": None, "used_command": None, "projected_command": None, "remaining_command": None,
            "reason": None}
    if not isinstance(observed, dict) or not isinstance(observed.get("commander"), str):
        return view
    if normalized(observed["commander"]) != normalized(commander):
        return view
    at = observed.get("observed_at")
    if type(at) not in (int, float) or not isfinite(at) or at > now:
        return view
    view["observed_at"] = at
    view["status"] = "stale" if now - at > 5 else "current"
    (raw_army, army), (raw_stock, stock), (raw_costs, costs) = (
        _display_counts(observed.get(field), field) for field in ("army", "stock", "command_cost"))
    eligible = observed.get("eligible")
    has_eligibility = isinstance(eligible, (list, tuple)) and all(isinstance(name, str) and name.strip()
                                                                  for name in eligible)
    eligible = eligible if has_eligibility else ()
    labels = {troop_key(name): name for name in (*raw_costs, *raw_army, *raw_stock, *eligible)}
    eligible_keys = {troop_key(name) for name in eligible}
    configured = plan.get("troops", {})
    shared = troop_override({"reserves": plan.get("refill", {}).get("reserves", {})},
                            {key: value for key, value in configured.items() if key != "commanders"})
    override = next((value for name, value in configured.get("commanders", {}).items()
                     if normalized(name) == normalized(commander)), {})
    rules = troop_override(shared, override)
    excluded = {troop_key(name) for name in rules["exclude"]}
    complete = (observed.get("complete_roster") is True and isinstance(observed.get("army"), dict)
                and len(raw_army) == len(army))
    view["complete_roster"] = complete
    for key, label in sorted(labels.items()):
        reserve = rules["reserves"].get(key, 0)
        view["rows"].append({"id": key, "name": label, "command_cost": costs.get(key) or None,
                             "army": army.get(key, 0 if complete else None), "stock": stock.get(key),
                             "reserve": reserve, "eligible": key in eligible_keys if has_eligibility else None,
                             "available": max(0, stock[key] - reserve) if key in stock else None,
                             "excluded": key in excluded})
    capacity = observed.get("capacity")
    if type(capacity) is int and 1 <= capacity <= 100_000:
        view["capacity"] = capacity
    if view["status"] != "current" or not complete:
        return view
    if any(count and not costs.get(key) for key, count in army.items()):
        return view
    view["used_command"] = sum(count * costs.get(key, 0) for key, count in army.items())
    final = troop_counts(desired, "selected troop counts")
    if rules.get("ratios"):
        if final:
            view["reason"] = "ratio mode requires percentages; manual counts are separate"
            return view
        if not has_eligibility or view["capacity"] is None or refill_remaining is None:
            view["reason"] = "ratio preview requires verified capacity, eligible troops and remaining refill budget"
            return view
        if any(troop_key(name) not in stock for name in rules["ratios"]):
            view["reason"] = "stock is unverified for one or more ratio troops"
            return view
        try:
            additions = allocate_troops(rules, view["capacity"], army, stock, costs, eligible, refill_remaining)
        except ValueError as error:
            view["reason"] = str(error)
            return view
        final = {**army, **{key: army.get(key, 0) + add for key, add in additions.items()}}
        view["ratio"] = ratio_mix_details(rules, final, costs)
    else:
        required = {troop_key(name) for name in rules["include"]}
        if any(final.get(key) == 0 for key in required):
            view["reason"] = "required troops must have a positive allocation"
            return view
        for key in required:
            final.setdefault(key, max(1, army.get(key, 0)))
    if any(key not in labels or (count and not costs.get(key)) for key, count in final.items()):
        view["reason"] = "selected troop or its command cost is unverified"
        return view
    projected = {**army, **final}
    view["projected_command"] = sum(count * costs.get(key, 0) for key, count in projected.items())
    if view["capacity"] is not None:
        view["remaining_command"] = view["capacity"] - view["projected_command"]
    increments = {key: count - army.get(key, 0) for key, count in final.items()}
    if any(add < 0 for add in increments.values()):
        view["reason"] = "selected counts would remove existing troops"
    elif any(projected.get(key, 0) for key in excluded):
        view["reason"] = "selected army contains an excluded troop"
    elif view["remaining_command"] is not None and view["remaining_command"] < 0:
        view["reason"] = "selected counts exceed command capacity"
    elif any(add > 0 and (key not in eligible_keys or key not in stock) for key, add in increments.items()):
        view["reason"] = "selected troop eligibility or available stock is unverified"
    elif any(add > 0 and add > max(0, stock[key] - rules["reserves"].get(key, 0))
             for key, add in increments.items()):
        view["reason"] = "selected counts exceed stock above the troop reserve"
    elif sum(increments.values()) > max(0, sum(stock.values()) - rules["global_reserve"]):
        view["reason"] = "selected counts exceed stock above the pooled reserve"
    return view
