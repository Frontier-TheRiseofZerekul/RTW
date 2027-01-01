"""Exact maintenance transitions shared by the runner and deterministic device fixtures."""
from copy import deepcopy
from math import isfinite

from control import ControlChanged, atomic_json, read_object
from maintenance import allocate_troops, choose_healing, choose_training, reconcile_training, troop_override
from policy import normalized, selection_lists


KINDS = ("refill", "training", "heal", "owned_speedup")
INTENT_FIELDS = {
    "refill": {"commander", "capacity", "allocation", "army_before", "stock_before"},
    "training": {"queue_id", "previous_job_id", "troop", "quantity", "spend"},
    "heal": {"queue_id", "previous_job_id", "selection", "units", "spend", "duration_seconds"},
    "owned_speedup": {"queue_id", "job_id", "item", "owned_before", "item_seconds"},
}


def count_map(value):
    return (isinstance(value, dict) and all(isinstance(k, str) and k.strip()
            and type(v) is int and v >= 0 for k, v in value.items()))


def name(value):
    return isinstance(value, str) and bool(value.strip())


def exact_job(job, state):
    return isinstance(job, dict) and name(job.get("id")) and job.get("state") == state


def fresh(observed, now):
    stamp = observed.get("observed_at") if isinstance(observed, dict) else None
    return type(stamp) in (int, float) and isfinite(stamp) and now - 5 <= stamp <= now


def proposal(kind, plan, observed, totals):
    """Build the intent from a complete observed preview and the live plan's budgets."""
    if plan.get("paused") or observed.get("ready") is not True:
        return None
    if kind == "refill":
        settings = plan.get("refill", {})
        commander = observed.get("commander")
        include, exclude = selection_lists(plan)
        if not settings.get("enabled") or not name(commander) or normalized(commander) not in include - exclude:
            return None
        army, stock, costs = (observed.get(key) for key in ("army", "stock", "command_cost"))
        if not all(count_map(data) for data in (army, stock, costs)) or observed.get("complete_roster") is not True:
            return None
        for data in (army, stock, costs):
            if any(normalized(k) != k for k in data):
                return None
        if not isinstance(observed.get("eligible"), (list, tuple)) or not all(map(name, observed["eligible"])):
            return None
        troop_settings = plan.get("troops", {})
        base = {k: v for k, v in troop_settings.items() if k != "commanders"}
        shared = troop_override({"reserves": settings["reserves"]}, base)
        overrides = {normalized(k): v for k, v in troop_settings.get("commanders", {}).items()}
        policy = troop_override(shared, overrides.get(normalized(commander), {}))
        try:
            allocation = allocate_troops(policy, observed.get("capacity"), army, stock, costs,
                                         observed["eligible"], settings["max_units_per_session"] - totals["refill_units"])
        except ValueError:
            return None
        if allocation and count_map(observed.get("selection")) and observed["selection"] == allocation:
            return {"commander": commander, "capacity": observed["capacity"], "allocation": allocation,
                    "army_before": army, "stock_before": stock}
        return None

    job = observed.get("job")
    if kind == "training":
        settings = plan.get("training", {})
        if not settings.get("enabled") or not exact_job(job, "free") or job["id"] not in settings["queues"]:
            return None
        if not all(count_map(observed.get(key)) for key in ("stock", "resources", "demand")):
            return None
        recipes = observed.get("recipes")
        if not isinstance(recipes, dict) or not all(name(k) and count_map(v) for k, v in recipes.items()):
            return None
        batch = choose_training(settings, observed["stock"], observed["resources"], totals["training_spend"],
                                totals["trained"], observed["demand"], recipes)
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
            return {"queue_id": job["id"], "job_id": job["job_id"], "item": observed["item"],
                    "owned_before": observed["owned_speedups"], "item_seconds": seconds}
        return None

    if kind == "heal" and exact_job(job, "free"):
        selected, wounded = observed.get("selection"), observed.get("wounded")
        costs, resources = observed.get("heal_cost"), observed.get("resources")
        if not all(count_map(data) for data in (selected, wounded, costs, resources)) or not selected or not any(costs.values()):
            return None
        if any(units <= 0 or wounded.get(troop, 0) < units for troop, units in selected.items()):
            return None
        duration = observed.get("duration_seconds")
        if type(duration) is not int or duration <= 0:
            return None
        choice = choose_healing(settings, {**observed, "heal_units": sum(selected.values())}, totals["heal_spend"], 0)
        if choice and choice["action"] == "heal":
            return {"queue_id": job["id"], "previous_job_id": job.get("job_id"), "selection": selected,
                    "units": choice["units"], "spend": choice["spend"], "duration_seconds": duration}
    return None


def confirmation(intent, observed):
    """Accept only a positive proof of the exact action; a timeout or empty screen is ambiguous."""
    if observed["observed_at"] < intent["at"]:
        return None
    kind = intent["kind"]
    if kind == "refill":
        army, stock = dict(intent["army_before"]), dict(intent["stock_before"])
        for troop, amount in intent["allocation"].items():
            army[troop] = army.get(troop, 0) + amount
            stock[troop] -= amount
        if (observed.get("saved") is True and observed.get("commander") == intent["commander"]
                and observed.get("capacity") == intent["capacity"] and count_map(observed.get("army"))
                and count_map(observed.get("stock")) and observed["army"] == army and observed["stock"] == stock):
            return {"army": army}
        return None

    job = observed.get("job")
    if not isinstance(job, dict) or job.get("id") != intent["queue_id"]:
        return None
    if (kind == "training" and name(job.get("job_id")) and type(job.get("quantity")) is int
            and count_map(job.get("spend"))):
        receipt = reconcile_training(intent, {**job, "observed_at": observed["observed_at"]})
        return {"job_id": receipt["observed_job_id"]} if receipt else None
    if kind == "heal":
        if (exact_job(job, "busy") and name(job.get("job_id")) and job["job_id"] != intent["previous_job_id"]
                and count_map(job.get("selection")) and job["selection"] == intent["selection"]
                and count_map(job.get("spend")) and job["spend"] == intent["spend"]):
            return {"job_id": job["job_id"]}
    if kind == "owned_speedup":
        applied = observed.get("applied")
        if (isinstance(applied, dict) and name(applied.get("id")) and applied.get("job_id") == intent["job_id"]
                and applied.get("item") == intent["item"] and type(applied.get("seconds")) is int
                and applied["seconds"] == intent["item_seconds"]
                and type(observed.get("owned_speedups")) is int and observed["owned_speedups"] == intent["owned_before"] - 1):
            return {"application_id": applied["id"]}
    return None


def empty_totals():
    return {"refill_units": 0, "heal_units": 0, "speedups": 0, "trained": {}, "training_spend": {}, "heal_spend": {}}


def add_counts(ledger, amounts):
    for key, count in amounts.items():
        ledger[key] = ledger.get(key, 0) + count


def valid_intent(value):
    if not isinstance(value, dict) or value.get("kind") not in KINDS:
        return False
    return (INTENT_FIELDS[value["kind"]] <= value.keys() and name(value.get("session_id"))
            and type(value.get("at")) in (int, float) and isfinite(value["at"])
            and isinstance(value.get("binding"), list) and len(value["binding"]) == 3
            and name(value.get("revision")))


def valid_session(value):
    if not isinstance(value, dict) or not isinstance(value.get("binding"), list) or len(value["binding"]) != 3:
        return False
    totals = value.get("totals")
    defaults = empty_totals()
    return (isinstance(totals, dict) and totals.keys() == defaults.keys()
            and all((count_map(totals[key]) if isinstance(default, dict)
                     else type(totals[key]) is int and totals[key] >= 0) for key, default in defaults.items()))


class MaintenanceFlow:
    """The supplied driver must provide a qualified observation and exact submit for each kind."""

    def __init__(self, path, binding, now):
        self.path, self.binding, self.now = path, binding, now
        self.data = read_object(path, {"pending": None, "receipts": [], "sessions": {}})
        if (set(self.data) != {"pending", "receipts", "sessions"} or not isinstance(self.data["receipts"], list)
                or not isinstance(self.data["sessions"], dict)
                or any(not valid_session(row) for row in self.data["sessions"].values())
                or any(not valid_intent(row) or not isinstance(row.get("proof"), dict) for row in self.data["receipts"])
                or (self.pending is not None and not valid_intent(self.pending))):
            raise ValueError("Invalid maintenance journal. Inspect it before restarting")

    @property
    def pending(self):
        return self.data["pending"]

    def totals(self, session_id):
        session = self.data["sessions"].get(session_id, {})
        if session and session.get("binding") != self.binding:
            raise ValueError("Maintenance session belongs to another emulator")
        return session.get("totals", empty_totals())

    def save(self, data):
        atomic_json(self.path, data)
        self.data = data

    def step(self, kind, plan, revision, driver, check_control):
        if self.pending is not None:
            return self.reconcile(driver)
        session = plan.get("session_id")
        if driver is None or kind not in driver.kinds or not name(session):
            return "adapter or session unavailable"
        observed = driver.observe(kind)
        details = proposal(kind, plan, observed, self.totals(session)) if fresh(observed, self.now()) else None
        if details is None:
            return "preview unreadable or outside plan limits"
        check_control()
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
        driver.submit(kind, intent)
        return self.reconcile(driver)

    def reconcile(self, driver):
        intent = self.pending
        if intent is None:
            return "idle"
        kind = intent["kind"]
        if intent["binding"] != self.binding or driver is None or kind not in driver.kinds:
            return "pending maintenance needs its qualified adapter and emulator"
        observed = driver.observe(kind)
        proof = confirmation(intent, observed) if fresh(observed, self.now()) else None
        if proof is None:
            return "pending maintenance has no exact receipt"
        session = intent["session_id"]
        if kind != "refill" and any(row.get("kind") == kind and row.get("binding") == self.binding
                                    and row.get("queue_id") == intent["queue_id"] and row.get("proof") == proof
                                    for row in self.data["receipts"]):
            return "pending maintenance receipt was already recorded"
        totals = deepcopy(self.totals(session))
        if kind == "refill":
            totals["refill_units"] += sum(intent["allocation"].values())
        elif kind == "training":
            add_counts(totals["trained"], {intent["troop"]: intent["quantity"]})
            add_counts(totals["training_spend"], intent["spend"])
        elif kind == "heal":
            totals["heal_units"] += intent["units"]
            add_counts(totals["heal_spend"], intent["spend"])
        else:
            totals["speedups"] += 1
        receipt = {**intent, "proof": proof, "verified_at": observed["observed_at"]}
        self.save({"pending": None, "receipts": [*self.data["receipts"], receipt][-100:],
                   "sessions": {**self.data["sessions"], session: {"binding": self.binding, "totals": totals}}})
        return "maintenance verified"
