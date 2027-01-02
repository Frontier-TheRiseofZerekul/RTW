"""Observed troop facts and offline previews for the RTA launcher."""
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
import re

from maintenance import troop_override
from policy import normalized, troop_key
from troop_roster import troop_roster_view


def amount(value, minimum=0):
    return value if type(value) is int and value >= minimum else None


def named_amounts(mapping, minimum=0):
    """Keep only unambiguous game labels and exact integer readings."""
    values, repeated = {}, set()
    if isinstance(mapping, dict):
        for name, value in mapping.items():
            if isinstance(name, str) and name.strip():
                key = troop_key(name)
                if key in values:
                    repeated.add(key)
                values[key] = name, amount(value, minimum)
    return {key: pair for key, pair in values.items() if key not in repeated}


def commander_entry(mapping, commander):
    if not isinstance(mapping, dict) or not commander:
        return {}
    matches = [value for name, value in mapping.items()
               if isinstance(name, str) and normalized(name) == normalized(commander)]
    return matches[0] if len(matches) == 1 and isinstance(matches[0], dict) else {}


def command_gauge(used, capacity):
    used, capacity = amount(used), amount(capacity, 1)
    return (used, capacity) if used is not None and capacity is not None and used <= capacity else (None, None)


@dataclass
class TroopEvidence:
    observed_used: int | None = None
    capacity: int | None = None
    source: str = "Unknown · no matching commander observation"
    stock: dict = field(default_factory=dict)
    costs: dict = field(default_factory=dict)
    complete: dict = field(default_factory=dict)

    def troop_names(self):
        return sorted({key: name for data in (self.stock, self.costs)
                       for key, (name, _) in data.items()}.values(), key=str.casefold)

def troop_evidence(report, inspection, commander, now):
    stamp = report.get("scanned")
    raw_stock = named_amounts(report.get("reserves_last_scan"))
    army = commander_entry(report.get("armies_last_scan"), commander)
    match = re.fullmatch(r"(\d+)\s*/\s*(\d+)", str(army.get("command", "")))
    gauge = command_gauge(*map(int, match.groups())) if match else (None, None)
    source = f"Last scan · {stamp} · may be stale" if isinstance(stamp, str) and stamp else "Last scan · time unknown"
    if gauge[0] is None and not raw_stock:
        source = "Unknown · no matching commander observation"
    result = TroopEvidence(*gauge, source, raw_stock)

    observed = commander_entry(report.get("troop_roster"), commander)
    if inspection and inspection.get("panel") == "troop_roster":
        prior = observed.get("observed_at")
        if type(prior) not in (int, float) or inspection["observed_at"] > prior:
            observed = inspection
        inspection = None
    seen = observed.get("observed_at")
    exact_match = isinstance(observed.get("commander"), str) and normalized(observed["commander"]) == normalized(commander)
    if exact_match and type(seen) in (int, float) and isfinite(seen) and 0 < seen <= now:
        stock = named_amounts(observed.get("stock"))
        costs = named_amounts(observed.get("command_cost"), 1)
        # Eligibility can attest to a troop's name even when its stock is unreadable.
        labels = observed.get("eligible")
        if isinstance(labels, list):
            for name in labels:
                if isinstance(name, str) and name.strip():
                    stock.setdefault(troop_key(name), (name, None))
        for key, (name, _) in named_amounts(observed.get("army")).items():
            stock.setdefault(key, (name, None))
        recent = now - seen <= 5
        label = datetime.fromtimestamp(seen).strftime("%H:%M:%S")
        source = f"{'Recent observation' if recent else 'Stale observation'} · {label}"
        result = TroopEvidence(capacity=amount(observed.get("capacity"), 1), source=source, stock=stock, costs=costs,
                               complete=observed if recent and observed.get("complete_roster") is True else {})

    if inspection and normalized(inspection.get("commander", "")) == normalized(commander) and (
        not exact_match or type(seen) not in (int, float) or inspection["observed_at"] > seen
    ):
        seen = inspection["observed_at"]
        command = inspection.get("command")
        command = command if isinstance(command, dict) else {}
        gauge = command_gauge(command.get("used"), command.get("capacity"))
        label = datetime.fromtimestamp(seen).strftime("%H:%M:%S")
        age = "Recent" if 0 <= now - seen <= 5 else "Stale"
        source = f"{age} Outfit observation · {label} · visible stock only"
        result = TroopEvidence(*gauge, source, named_amounts(inspection.get("visible_reserves")))
    return result


def troop_preview(report, evidence, commander, troops, refill, session, override):
    """Project from current evidence with the same policy and allocator as the runner."""
    base = {key: value for key, value in troops.items() if key != "commanders"}
    overrides = troops.get("commanders", {})
    if override is not None and commander:
        overrides = {name: rule for name, rule in overrides.items() if normalized(name) != normalized(commander)}
        overrides[commander] = {key: value for key, value in override.items() if key != "name"}
    named = commander_entry(overrides, commander)
    floors = {}
    for mapping in (refill.get("reserves"), base.get("reserves"), named.get("reserves")):
        for key, (_, count) in named_amounts(mapping).items():
            if count is not None:
                floors[key] = max(floors.get(key, 0), count)
    if not commander:
        return floors, "Choose a commander to see command capacity and calculate a troop mix."

    capacity = f"{evidence.capacity:,}" if evidence.capacity is not None else "unknown"
    observed = evidence.observed_used
    try:
        rules = troop_override(troop_override({"reserves": refill.get("reserves", {})}, base), named)
    except ValueError as error:
        return floors, f"Command capacity {capacity}. {error}"

    if not evidence.complete:
        used = f"{observed:,}" if observed is not None else "unknown"
        remaining = evidence.capacity - observed if observed is not None and evidence.capacity is not None else None
        free = f"{remaining:,}" if remaining is not None else "unknown"
        return floors, (f"Observed command · {used} used · {free} remaining · capacity {capacity}. "
                        "A current named army, troop costs and stock are needed to preview changes.")

    plan = {"troops": {**base, "commanders": overrides}, "refill": refill}
    manual = rules.get("manual", {})
    spent = report.get("maintenance", {}).get("refilled_troops")
    limit = amount(refill.get("max_units_per_session"))
    budget = (max(0, limit - spent) if session and report.get("session_id") == session
              and limit is not None and amount(spent) is not None else None)
    view = troop_roster_view(plan, evidence.complete, commander, manual, now=evidence.complete["observed_at"],
                            refill_remaining=budget)
    observed = view["used_command"]
    used = f"{observed:,}" if observed is not None else "unknown"
    remaining = view["remaining_command"]
    projected = view["projected_command"]
    header = f"Observed command · {used} used · capacity {capacity}."
    if view["reason"]:
        return floors, f"{header} {view['reason'].capitalize()}."
    ratio = view.get("ratio")
    if ratio:
        labels = {troop_key(name): name for name in evidence.troop_names()}
        distribution = ratio["final_units"] if ratio["basis"] == "headcount" else ratio["final_command"]
        total = sum(distribution.values())
        mix = ", ".join(f"{labels.get(key, key)} {count:,} ({distribution[key] / total:.2%})"
                        for key, count in ratio["final_units"].items())
        basis = "headcount" if ratio["basis"] == "headcount" else "command"
        header = f"{header} Projected mix by {basis} · {mix}."
    if projected is None or remaining is None:
        return floors, f"{header} Projected command is unknown."
    label = "Before automatic fill" if rules.get("auto_fill") else "Projected command"
    return floors, f"{header} {label} · {projected:,} used · {remaining:,} remaining."
