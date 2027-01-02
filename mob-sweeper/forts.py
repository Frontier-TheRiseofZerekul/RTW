"""Choose and reconcile commander transfers using verified native fort observations."""

from dataclasses import dataclass
from math import isfinite
import re
from uuid import uuid4

from control import atomic_json, fields, integer, read_object
from policy import (configured_sweep_rules, normalized, occupied, roster_status, sweep_target_block,
                    target_commander_allowed)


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
class FortMoveOrigin:
    """A named commander's native base observed in the current transfer preparation."""

    commander: str
    base: Coordinates
    observed_at: float
    revision: str
    binding: tuple
    evidence: str


@dataclass(frozen=True)
class FortMoveQuote:
    point: tuple[float, float]
    seconds: int
    stamina_cost: int
    available_stamina: int


@dataclass(frozen=True)
class TransferObservation:
    commander: str
    origin: Coordinates
    destination: Coordinates
    state: str
    remaining_seconds: int | None
    observed_at: float
    binding: tuple
    evidence: str | None = None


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


def targets_for(plan, army, rule, survey, reserved_tiles):
    return {target.coordinates for target in survey.targets
            if target.coordinates not in reserved_tiles and target.name
            and not sweep_target_block(rule, target.level, target.name)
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
    rules = configured_sweep_rules(plan)
    named = {normalized(rule["commander"]): rule for rule in rules if "commander" in rule}
    automatic = next((rule for rule in rules if "commander" not in rule), None)
    eligible = []
    for army in ready:
        name = normalized(army.commander)
        rule = named.get(name, automatic)
        if (army.base == source.base and rule is not None
                and type(army.stamina) is int and army.stamina >= rule["min_stamina"]
                and name not in busy and not occupied(active_orders, commander=army.commander)
                and not roster_status(plan, reserved_names, army.commander)):
            eligible.append((army, rule))
    if not eligible or len({normalized(army.commander) for army, _ in eligible}) != len(eligible):
        return None
    eligible.sort(key=lambda entry: (-entry[0].stamina, normalized(entry[0].commander)))
    reserved_tiles = set(reserved_tiles)
    reserved_tiles.update(tuple(order["coordinates"]) for order in active_orders)
    home_targets = {army.commander: targets_for(plan, army, rule, source, reserved_tiles) for army, rule in eligible}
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
    for army, rule in eligible:
        matches = []
        for fort, survey in candidates:
            available = len(targets_for(plan, army, rule, survey, reserved_tiles))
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
    if (observation.state == "traveling" and observation.evidence == "native commander transfer route"
            and type(observation.remaining_seconds) is int and observation.remaining_seconds > 0):
        return "traveling"
    if (observation.state == "stationed" and observation.evidence == "native stationed fort roster"
            and (observation.remaining_seconds is None or type(observation.remaining_seconds) is int
                 and observation.remaining_seconds == 0)):
        return "stationed"
    return None


# Match the native adapter's observation cooldown after an unreadable garrison.
FORT_ARRIVAL_RECHECK_SECONDS = 60


class FortTransferJournal:
    """Preserve native Move intents and receipts separately from battle reports."""

    unresolved = frozenset({"submission_unverified", "traveling", "arrival_unknown"})

    def __init__(self, path, binding):
        self.path = path
        self.binding = tuple(binding)
        saved = read_object(path, {"version": 1, "orders": []})
        orders = saved.get("orders")
        required = {"id", "binding", "commander", "origin", "destination", "revision", "session_id",
                    "attempted_at", "stamina_cost", "preview_seconds", "due_at", "state"}
        if (saved.get("version") != 1 or not isinstance(orders, list)
                or any(not isinstance(row, dict) or not required <= row.keys()
                       or row["state"] not in self.unresolved | {"not_invoked", "stationed"} for row in orders)):
            raise ValueError("Invalid native fort transfer journal")
        self._orders = orders

    def orders(self):
        return [row for row in self._orders if row["binding"] == list(self.binding)]

    def active(self):
        return [row for row in self.orders() if row["state"] in self.unresolved]

    def holds(self, commander):
        return any(normalized(row["commander"]) == normalized(commander) for row in self.active())

    @staticmethod
    def verified_station(row):
        receipt = row.get("stationed_receipt")
        if row["state"] != "stationed" or not isinstance(receipt, dict):
            return False
        seen, attempted = receipt.get("observed_at"), row["attempted_at"]
        destination = row["destination"]
        remaining = receipt.get("remaining_seconds")
        return (receipt.get("evidence") == "native stationed fort roster"
                and (remaining is None or type(remaining) is int and remaining == 0)
                and type(seen) in (float, int) and isfinite(seen)
                and type(attempted) in (float, int) and attempted <= seen
                and isinstance(destination, list) and len(destination) == 2
                and all(type(axis) is int for axis in destination))

    def stations(self):
        """Return only current positive garrison proof. A newer uncertain Move supersedes it."""
        latest = {}
        for row in self.orders():
            if row["state"] != "not_invoked":
                latest[normalized(row["commander"])] = row
        return {name: row for name, row in latest.items() if self.verified_station(row)}

    def station(self, commander, *, order_id=None):
        name = normalized(commander)
        if order_id is None:
            return self.stations().get(name)
        matches = [row for row in self.orders() if row["id"] == order_id
                   and normalized(row["commander"]) == name and self.verified_station(row)]
        return matches[0] if len(matches) == 1 else None

    def reserved_stamina(self, session_id):
        return sum(row["stamina_cost"] for row in self.orders()
                   if row["session_id"] == session_id and row["state"] != "not_invoked")

    def _save(self, orders):
        atomic_json(self.path, {"version": 1, "orders": orders})
        self._orders = orders

    def _update(self, updates):
        self._save([row | updates[row["id"]] if row["id"] in updates else row for row in self._orders])

    def begin(self, transfer, fort, quote, session_id, now, *, frame_id=None):
        station = self.station(transfer.commander)
        if (transfer.binding != self.binding or fort.binding != self.binding or fort.revision != transfer.revision
                or (station is not None and transfer.destination == tuple(station["destination"]))
                or not fort.observed_at <= now or fort.base != transfer.destination
                or fort.access not in ("owned", "authorized") or transfer.origin == transfer.destination
                or type(fort.available_slots) is not int
                or fort.available_slots <= sum(tuple(row["destination"]) == fort.base for row in self.active())
                or self.holds(transfer.commander)
                or type(quote.seconds) is not int or quote.seconds <= 0
                or type(quote.stamina_cost) is not int or type(quote.available_stamina) is not int
                or not 0 <= quote.stamina_cost <= quote.available_stamina):
            return None
        row = {"id": uuid4().hex, "binding": list(self.binding), "commander": transfer.commander,
               "origin": list(transfer.origin), "destination": list(transfer.destination),
               "revision": transfer.revision, "session_id": session_id, "attempted_at": now,
               "stamina_cost": quote.stamina_cost, "preview_seconds": quote.seconds, "preview_frame_id": frame_id,
               "state": "submission_unverified", "due_at": now + quote.seconds}
        self._save([*self._orders, row])
        return row["id"]

    def not_invoked(self, order_id):
        if any(row["id"] == order_id and row["state"] == "submission_unverified" for row in self.active()):
            self._update({order_id: {"state": "not_invoked", "due_at": None}})

    def observe(self, observation, now, max_age, *, frame_id=None):
        for row in self.active():
            if observation.observed_at <= row.get("observed_at", row["attempted_at"]):
                continue
            transfer = Transfer(row["commander"], tuple(row["origin"]), tuple(row["destination"]),
                                row["revision"], self.binding)
            state = transfer_status(transfer, observation, attempted_at=row["attempted_at"], now=now, max_age=max_age)
            if state is None:
                continue
            due = observation.observed_at + observation.remaining_seconds if state == "traveling" else None
            receipt_kind = "route_receipt" if state == "traveling" else "stationed_receipt"
            receipt = {"observed_at": observation.observed_at, "remaining_seconds": observation.remaining_seconds,
                       "evidence": observation.evidence, "frame_id": frame_id}
            self._update({row["id"]: {"state": state, "observed_at": observation.observed_at,
                                      "remaining_seconds": observation.remaining_seconds, "due_at": due,
                                      "arrival_check_at": None, receipt_kind: row.get(receipt_kind, receipt)}})
            return True
        return False

    @staticmethod
    def observation_at(row):
        if row["state"] == "arrival_unknown":
            return row.get("arrival_check_at", row["attempted_at"] + row["preview_seconds"])
        return row["due_at"]

    def next_due(self, *, include_rechecks=True):
        return min((self.observation_at(row) for row in self.active()
                    if include_rechecks or row["state"] != "arrival_unknown"), default=None)

    def expire(self, now, *, checked_arrival=None):
        updates = {}
        for row in self.active():
            key, due = row["id"], row["due_at"]
            if due is not None and due <= now:
                updates[key] = {"state": "arrival_unknown", "due_at": None, "arrival_check_at": due}
            if key == checked_arrival and (row["state"] == "arrival_unknown" or key in updates):
                updates.setdefault(key, {})["arrival_check_at"] = now + FORT_ARRIVAL_RECHECK_SECONDS
        if updates:
            self._update(updates)
