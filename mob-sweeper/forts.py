"""Choose and reconcile commander transfers using verified native fort observations."""

from dataclasses import dataclass
import re

from control import fields, integer
from policy import global_mob_levels, mob_type_matches, normalized, occupied, roster_status, target_commander_allowed


Coordinates = tuple[int, int]


@dataclass(frozen=True)
class ReadyArmy:
    commander: str
    base: Coordinates
    stamina: int


@dataclass(frozen=True)
class FortTarget:
    coordinates: Coordinates
    name: str
    level: int


@dataclass(frozen=True)
class BaseSearch:
    base: Coordinates
    targets: tuple[FortTarget, ...]
    complete: bool
    observed_at: float
    revision: str
    binding: tuple


@dataclass(frozen=True)
class Fort:
    base: Coordinates
    access: str
    available_slots: int | None
    observed_at: float
    revision: str
    binding: tuple


@dataclass(frozen=True)
class Transfer:
    commander: str
    origin: Coordinates
    destination: Coordinates
    revision: str
    binding: tuple


@dataclass(frozen=True)
class TransferObservation:
    commander: str
    origin: Coordinates
    destination: Coordinates
    state: str
    remaining_seconds: int | None
    observed_at: float
    binding: tuple


def configured_coordinates(values, label):
    if not isinstance(values, list):
        raise ValueError(f"{label} must be a list of map coordinates")
    coordinates = []
    for value in values:
        match = re.fullmatch(r"\s*(\d{1,4})\s*,\s*(\d{1,4})\s*", value) if isinstance(value, str) else None
        if match is None:
            raise ValueError(f"{label} expects coordinates in X,Y form")
        coordinates.append(tuple(map(int, match.groups())))
    if len(set(coordinates)) != len(coordinates):
        raise ValueError(f"{label} repeats a fort coordinate")
    return coordinates


def validate_forts(settings):
    fields(settings, {"enabled", "mobs_per_ready_commander", "minimum_fort_targets", "preferred", "excluded"},
           "forts")
    if "enabled" in settings and type(settings["enabled"]) is not bool:
        raise ValueError("forts.enabled must be true or false")
    for key in ("mobs_per_ready_commander", "minimum_fort_targets"):
        if key in settings:
            integer(settings[key], 1, 1_000_000_000, f"forts.{key}")
    preferred = configured_coordinates(settings.get("preferred", []), "forts.preferred")
    excluded = configured_coordinates(settings.get("excluded", []), "forts.excluded")
    if set(preferred) & set(excluded):
        raise ValueError("forts.preferred conflicts with forts.excluded")


def same_scope(observation, revision, binding, now, max_age):
    return (observation.revision == revision and observation.binding == binding
            and 0 <= now - observation.observed_at <= max_age)


def targets_for(plan, army, survey, reserved_tiles):
    levels = global_mob_levels(plan)
    auto = plan.get("selection", {}).get("auto", {})
    rule = next((row for row in plan.get("sweep", []) if normalized(row["commander"]) == normalized(army.commander)), {})
    minimum = rule.get("min_level", levels["min_level"])
    maximum = rule.get("max_level", levels["max_level"])
    avoided = rule.get("avoid", auto.get("avoid", []))
    return {target.coordinates for target in survey.targets
            if target.coordinates not in reserved_tiles and target.name and minimum <= target.level <= maximum
            and not any(mob_type_matches(target.name, kind) for kind in avoided)
            and target_commander_allowed(plan, target.name, army.commander)}


def home_has_enough_targets(army_targets, per_commander):
    """Reserve distinct eligible targets for each ready commander at the requested density."""
    if (any(len(targets) < per_commander for targets in army_targets.values())
            or len(set().union(*army_targets.values())) < len(army_targets) * per_commander):
        return False
    options = {commander: sorted(targets) for commander, targets in army_targets.items()}
    assigned = {}

    def reserve(commander, seen):
        for tile in options[commander]:
            if tile in seen:
                continue
            seen.add(tile)
            incumbent = assigned.get(tile)
            if incumbent is None or reserve(incumbent, seen):
                assigned[tile] = commander
                return True
        return False

    return all(reserve(commander, set())
               for commander in sorted(options, key=lambda name: len(options[name]))
               for _ in range(per_commander))


def choose_transfer(plan, source, forts, surveys, ready, *, revision, binding, now, max_age,
                    reserved_names=(), reserved_tiles=(), active_orders=(), pending=()):
    """Offer one transfer, leaving native movement preview and submission to the runner."""
    settings = plan.get("forts", {})
    if (plan.get("paused") or not settings.get("enabled")
            or not source.complete or not same_scope(source, revision, binding, now, max_age)):
        return None
    busy = {normalized(move.commander) for move in pending}
    named = {normalized(rule["commander"]): rule for rule in plan.get("sweep", [])}
    auto = plan.get("selection", {}).get("auto", {})
    eligible = sorted((army for army in ready if army.base == source.base
                       and type(army.stamina) is int and army.stamina >= 0
                       and army.stamina >= named.get(normalized(army.commander), {}).get("min_stamina",
                                                                                        auto.get("min_stamina", 1))
                       and normalized(army.commander) not in busy
                       and not occupied(active_orders, commander=army.commander)
                       and not roster_status(plan, reserved_names, army.commander)),
                      key=lambda army: (-army.stamina, normalized(army.commander)))
    if not eligible or len({normalized(army.commander) for army in eligible}) != len(eligible):
        return None
    reserved_tiles = set(reserved_tiles)
    reserved_tiles.update(tuple(order["coordinates"]) for order in active_orders)
    home_targets = {army.commander: targets_for(plan, army, source, reserved_tiles) for army in eligible}
    if home_has_enough_targets(home_targets, settings.get("mobs_per_ready_commander", 1)):
        return None
    preferred = {base: index for index, base in enumerate(configured_coordinates(settings.get("preferred", []),
                                                                                  "forts.preferred"))}
    excluded = set(configured_coordinates(settings.get("excluded", []), "forts.excluded"))
    candidates = []
    duplicate_bases = {fort.base for index, fort in enumerate(forts)
                       if any(other.base == fort.base for other in forts[:index])}
    for fort in forts:
        observations = [search for search in surveys if search.base == fort.base
                        and same_scope(search, revision, binding, now, max_age)]
        if (fort.base == source.base or fort.base in excluded or fort.base in duplicate_bases
                or fort.access not in ("owned", "authorized")
                or not same_scope(fort, revision, binding, now, max_age)
                or type(fort.available_slots) is not int
                or fort.available_slots <= sum(move.destination == fort.base for move in pending)
                or len(observations) != 1):
            continue
        candidates.append((fort, observations[0]))
    for army in eligible:
        matches = []
        for fort, survey in candidates:
            available = len(targets_for(plan, army, survey, reserved_tiles))
            if available >= settings.get("minimum_fort_targets", 1):
                distance = sum((point - current) ** 2 for point, current in zip(fort.base, source.base))
                matches.append((preferred.get(fort.base, len(preferred)), -available, distance, fort.base))
        if matches:
            return Transfer(army.commander, source.base, min(matches)[-1], revision, binding)
    return None


def transfer_status(transfer, observation, *, attempted_at, now, max_age):
    """Accept a fresh native route or arrived roster, independently of the planned ETA."""
    if (observation.binding != transfer.binding or normalized(observation.commander) != normalized(transfer.commander)
            or (observation.origin, observation.destination) != (transfer.origin, transfer.destination)
            or not attempted_at <= observation.observed_at <= now
            or now - observation.observed_at > max_age):
        return None
    if observation.state == "traveling" and type(observation.remaining_seconds) is int and observation.remaining_seconds > 0:
        return "traveling"
    if observation.state == "stationed" and (observation.remaining_seconds is None
                                             or type(observation.remaining_seconds) is int
                                             and observation.remaining_seconds == 0):
        return "stationed"
    return None
