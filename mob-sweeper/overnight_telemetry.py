"""Durable, read-only collector for RTA's dispatch, battle, maintenance and input evidence."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
from math import ceil
import os
from pathlib import Path
import sqlite3
import sys
from time import sleep, time
import unicodedata
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from control import reported_actions


REWARDS = ("wood", "stone", "ore", "grain", "gold", "commander_xp", "fellowship_xp", "ring_xp",
           "gems", "mathom_coins")
OUTCOMES = ("victory", "defeat", "draw")
DOCUMENTS = ("dispatch.json", "maintenance_receipts.json", "report.json")
LEGACY_SEND_POSITION = ((1358 - 18) / 1420, (743 - 23) / 796)
FEATURES = ("sweep", "refill", "heal", "training", "levy", "owned_speedup", "recall_speedup", "outfit", "forts")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fact (
    kind TEXT NOT NULL, id TEXT NOT NULL, occurred REAL NOT NULL,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (kind, id)
);
CREATE INDEX IF NOT EXISTS fact_window ON fact (kind, occurred);
"""


def json_text(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def identity(*parts):
    return sha256(json_text(parts).encode("utf-8")).hexdigest()


def name_key(value):
    value = unicodedata.normalize("NFD", value.casefold())
    return "".join(char for char in value if unicodedata.category(char) != "Mn").strip()


def order_identity(row, clock="attempted_at"):
    return identity(row["binding"], name_key(row["commander"]), row["coordinates"], row["level"], row[clock])


def when(value):
    if type(value) not in (int, float) or not 0 < value < 10**12:
        raise ValueError("Missing or invalid evidence timestamp")
    return value


def wall_time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Use an ISO timestamp with its UTC offset")
    return parsed.timestamp()


class Ledger:
    def __init__(self, path, start=None, end=None):
        self.path = Path(path).resolve()
        if start is None:
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=2)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=5)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            window = json_text({"start": start, "end": end})
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO meta VALUES ('window', ?)", (window,))
                if self.meta("window") != json.loads(window):
                    raise ValueError("This ledger belongs to a different reporting window")

    def close(self):
        self.db.close()

    def meta(self, name):
        row = self.db.execute("SELECT value FROM meta WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def mark(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, json_text(value)))

    def retain(self, kind, key, occurred, body, observed):
        self.db.execute("""
            INSERT INTO fact VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (kind, id) DO UPDATE SET last_seen=excluded.last_seen, body=excluded.body
            WHERE fact.body != excluded.body
            """, (kind, key, when(occurred), observed, observed, json_text(body)))

    def observations(self, kind):
        return ((key, at, json.loads(body)) for key, at, body in self.db.execute(
            "SELECT id, occurred, body FROM fact WHERE kind=? ORDER BY occurred, id", (kind,)))


def stage(ledger, kind, row, observed):
    order = order_identity(row)
    ledger.retain("order." + kind, order, row["attempted_at"], row, observed)
    return order


def battle(ledger, row, observed):
    order = stage(ledger, "battle", row, observed)
    key = order_identity(row, "reported_at")
    # Keep distinct evidence revisions, including later exact casualty review.
    version = identity(key, row)
    ledger.retain("battle", version, row["reported_at"], {"battle_id": key, "order_id": order, "receipt": row}, observed)


def collect_dispatch(ledger, document, observed):
    if pending := document.get("pending"):
        stage(ledger, "intent", pending, observed)
    for march in document["marches"]:
        if march.get("report_checked_at") is not None:
            stage(ledger, "return", march, observed)
        elif march.get("dispatch_unverified"):
            stage(ledger, "unconfirmed", march, observed)
        else:
            stage(ledger, "outbound", march, observed)
    for receipt in document["receipts"]:
        if receipt.get("result") in OUTCOMES:
            battle(ledger, receipt, observed)
    for session in document.get("sessions", {}).values():
        for row in session.get("unverified_battles", ()):
            stage(ledger, "unconfirmed", row, observed)


def maintenance_identity(row):
    proof = row["proof"]
    proof_id = proof.get("application_id") or proof.get("job_id")
    return identity(row["binding"], row["kind"], row.get("queue_id"), proof_id or row["at"])


def collect_maintenance(ledger, document, observed):
    for row in document["receipts"]:
        proof = row.get("proof")
        if isinstance(proof, dict) and row.get("verified_at") is not None:
            ledger.retain("maintenance", maintenance_identity(row), row["verified_at"], row, observed)


def collect_report(ledger, report, observed):
    updated = datetime.fromisoformat(report["updated"]).timestamp()
    source = report.get("runner_source") or {}
    context = report.get("run_context") or {}
    observer = report.get("observer") or {}
    plan = report.get("effective_plan") or {}
    revision = source.get("git_revision") or source.get("source_sha256")
    key = identity(report.get("run_id"), observer.get("run_id"), revision, report.get("effective_plan_revision"),
                   context.get("config_sha256"))
    body = {"updated": report["updated"], "updated_at": updated, "run_id": report.get("run_id"),
            "observer_run": observer.get("run_id"),
            "revision": revision, "state": report.get("state"), "session_id": report.get("session_id"),
            "effective_plan_revision": report.get("effective_plan_revision"),
            "start_estimate": updated - 60 * report.get("minutes_running", 0),
            "plan_file": context.get("plan_file"), "config_sha256": context.get("config_sha256"),
            "effective_plan": plan, "peak_sample": report.get("confirmed_concurrency"),
            "timings": report.get("timings", {}), "actions": reported_actions(report),
            "observer_gap": observer.get("gap")}
    if updated < ledger.meta("window")["start"]:
        ledger.retain("baseline.report", key, updated, {
            "updated": report["updated"], "session_id": report.get("session_id"), "revision": revision,
            "verified_session": report.get("verified_session", {}),
        }, observed)
    ledger.retain("run", key, updated, body, observed)
    if type(body["peak_sample"]) is int and updated >= ledger.meta("window")["start"]:
        ledger.retain("concurrency.sample", identity(key, body["peak_sample"]), updated,
                      {"run": key, "count": body["peak_sample"]}, observed)
    if watchdog := report.get("scheduler", {}).get("last_watchdog"):
        ledger.retain("watchdog", identity(key, watchdog), updated, {"run": key, **watchdog}, observed)
    ledger.mark("latest_runner_update", updated)


def collect_trace(ledger, path, observed, start):
    with path.open("rb") as stream:
        for data in stream:
            if not data.endswith(b"\n"):
                break
            event = json.loads(data)
            at = event.get("time", event.get("at"))
            if type(at) not in (int, float) or at < start:
                continue
            if event.get("input_id") and (event.get("kind") == "input" or "action" in event):
                if event.get("result") not in ("sent", "unconfirmed"):
                    continue
                # The per-run trace and observer feed can describe the same exact input.
                suffix = "observer" if event.get("kind") == "input" else "trace"
                ledger.retain("input." + suffix, event["input_id"], at, event, observed)
                if order := event.get("dispatch_order"):
                    link_submission(ledger, order, event["input_id"], observed,
                                    run_id=event.get("run_id") or event.get("observer_run"),
                                    revision=event.get("runner_revision"))
            elif event.get("kind") in ("progress", "observer_gap", "shutdown", "blocked_input"):
                key = identity(event.get("observer_run"), event.get("feed_sequence"), event)
                ledger.retain("observer." + event["kind"], key, at, event, observed)
            elif event.get("kind") == "timing" and event.get("stage") in (
                "screen_observation_timeout", "screen_timeout", "adb_input"
            ):
                key = identity(event.get("observer_run"), event.get("feed_sequence"), event)
                ledger.retain("observer.timing." + event["stage"], key, at, event, observed)


def link_submission(ledger, order, input_id, observed, *, run_id=None, revision=None):
    key = stage(ledger, "submission", order, observed)
    ledger.retain("submission.input", identity(key, input_id), order["attempted_at"],
                  {"order_id": key, "input_id": input_id, "run_id": run_id, "revision": revision}, observed)


def collect_submission(ledger, path, observed):
    with ZipFile(path) as archive:
        entry = archive.getinfo("manifest.json")
        if entry.file_size > 128 * 1024:
            raise ValueError("Oversize decision evidence manifest")
        manifest = json.loads(archive.read(entry))
    decision = manifest.get("decision", {})
    order, input_id = decision.get("order"), decision.get("input_id")
    if isinstance(order, dict) and input_id:
        link_submission(ledger, order, input_id, observed,
                        run_id=manifest.get("run_id"), revision=manifest.get("git_revision"))
        evidence = [event for event in manifest.get("inputs", ())
                    if event.get("input_id") == input_id and event.get("mutation") is True]
        if len(evidence) == 1:
            ledger.retain("input.manifest", input_id, evidence[0]["at"], evidence[0], observed)


class Collector:
    def __init__(self, source, ledger):
        self.source = Path(source).resolve()
        self.ledger = ledger
        self.start = ledger.meta("window")["start"]
        self.files = {}
        self.failures = {}

    def scan(self, now=None):
        now = time() if now is None else now
        errors = {}
        readers = dict(zip(DOCUMENTS, (collect_dispatch, collect_maintenance, collect_report)))
        files = [(self.source / name, reader, "document") for name, reader in readers.items()]
        runtime = self.source / ".tmp"
        for glob in ("*.jsonl", "*.jsonl.1", "*/events.previous.jsonl", "*/events.jsonl"):
            files.extend((path, collect_trace, "trace") for path in runtime.glob(glob))
        files.extend((path, collect_submission, "bundle")
                     for path in runtime.glob("decision-evidence/dispatch-submitted*.zip"))
        with self.ledger.db:
            for path, reader, kind in files:
                try:
                    status = path.stat()
                    signature = status.st_mtime_ns, status.st_size, status.st_ino
                    if self.files.get(path) == signature:
                        continue
                    self.ledger.db.execute("SAVEPOINT source_document")
                    try:
                        if kind == "document":
                            if status.st_size > 32 * 1024 * 1024:
                                raise ValueError("Oversize runner evidence document")
                            with path.open(encoding="utf-8-sig") as stream:
                                reader(self.ledger, json.load(stream), now)
                        elif kind == "trace":
                            reader(self.ledger, path, now, self.start)
                        else:
                            reader(self.ledger, path, now)
                    except (OSError, ValueError, KeyError, TypeError, BadZipFile):
                        self.ledger.db.execute("ROLLBACK TO source_document")
                        raise
                    finally:
                        self.ledger.db.execute("RELEASE source_document")
                    self.files[path] = signature
                    self.failures.pop(path, None)
                except (OSError, ValueError, KeyError, TypeError, BadZipFile) as error:
                    name = str(path.relative_to(self.source))
                    message = f"{type(error).__name__}: {error}"
                    errors[name] = message
                    if self.failures.get(path) != message:
                        self.ledger.retain("source.failure", identity(name, now), now,
                                           {"source": name, "error": message}, now)
                        self.failures[path] = message
            self.ledger.mark("collector", {"checked_at": now, "source": str(self.source), "errors": errors})
            if self.ledger.meta("first_capture") is None:
                self.ledger.mark("first_capture", now)
        return errors


def nonnegative_int(value):
    return type(value) is int and value >= 0


def tally(values):
    values = list(values)
    observed = [value for value in values if nonnegative_int(value)]
    return {"known_total": sum(observed) if observed else None,
            "observed": len(observed), "unknown": len(values) - len(observed)}


def consistent(values):
    values = set(value for value in values if nonnegative_int(value))
    return next(iter(values)) if len(values) == 1 else None


def exact_battles(ledger, as_of):
    versions = defaultdict(list)
    for _, reported, row in ledger.observations("battle"):
        if reported <= as_of:
            versions[row["battle_id"]].append(row)
    battles, conflicts = {}, []
    for battle_id, evidence in versions.items():
        receipts = [row["receipt"] for row in evidence]
        order_ids = {row["order_id"] for row in evidence}
        outcomes = {row["result"] for row in receipts}
        if len(order_ids) != 1 or len(outcomes) != 1:
            conflicts.append(battle_id)
            continue
        order_id = next(iter(order_ids))
        first = receipts[0]
        battles[battle_id] = {
            "id": battle_id, "order_id": order_id, "commander": first["commander"],
            "attempted_at": first["attempted_at"], "reported_at": first["reported_at"],
            "session_id": first.get("session_id"), "result": next(iter(outcomes)),
            "rewards": {key: consistent((row.get("rewards") or {}).get(key) for row in receipts)
                        for key in REWARDS},
            "losses": consistent(row.get("losses") for row in receipts),
            **{key: consistent((row.get("casualties") or {}).get(key) for row in receipts)
               for key in ("wounded", "dead")},
        }
    per_order = Counter(row["order_id"] for row in battles.values())
    duplicates = [key for key, row in battles.items() if per_order[row["order_id"]] > 1]
    for key in duplicates:
        del battles[key]
    return battles, sorted(conflicts + duplicates)


def input_stats(inputs, start, end):
    def distribution(values):
        values = sorted(value for value in values if type(value) in (int, float) and 0 <= value < 10**9)
        return {"samples": len(values), "p50_ms": round(values[ceil(len(values) * 0.50) - 1], 3) if values else None,
                "p95_ms": round(values[ceil(len(values) * 0.95) - 1], 3) if values else None,
                "max_ms": round(values[-1], 3) if values else None}

    current = [value for value in inputs.values() if start <= value["at"] <= end]
    return {
        "inputs": len(current),
        "sent": sum(row["result"] == "sent" for row in current),
        "unconfirmed": sum(row["result"] == "unconfirmed" for row in current),
        "adb_call": distribution(row.get("dispatch_ms") for row in current),
        "decision_to_input": distribution(
            (row["at"] - row["ready_time"]) * 1000 for row in current if row.get("ready_time") is not None),
    }


def exact_inputs(ledger):
    inputs = {}
    for kind in ("input.manifest", "input.observer", "input.trace"):
        for key, at, row in ledger.observations(kind):
            inputs[key] = {**inputs.get(key, {}), **row, "at": at}
    return inputs


def updated_at(run):
    return run["updated_at"] if "updated_at" in run else datetime.fromisoformat(run["updated"]).timestamp()


def summarize(path, now=None):
    ledger = Ledger(path)
    try:
        return summarize_ledger(ledger, time() if now is None else now)
    finally:
        ledger.close()


def summarize_ledger(ledger, as_of):
    window = ledger.meta("window")
    start = window["start"]
    end = min(as_of, window["end"]) if window["end"] is not None else as_of
    elapsed = max(0, end - start)
    in_window = lambda at: start <= at <= end
    battles, conflicts = exact_battles(ledger, end)
    completed = {key: battle for key, battle in battles.items() if in_window(battle["attempted_at"])}
    inputs = exact_inputs(ledger)
    saved = defaultdict(dict)
    for status in ("intent", "submission", "unconfirmed", "outbound", "return", "battle"):
        for key, attempted, row in ledger.observations("order." + status):
            if in_window(attempted):
                saved[key][status] = row
    battle_by_order = {row["order_id"]: row for row in completed.values()}
    exact_links = defaultdict(set)
    submission_sources = {}
    for _, _, row in ledger.observations("submission.input"):
        if row["order_id"] in saved and row["input_id"] in inputs:
            exact_links[row["order_id"]].add(row["input_id"])
            submission_sources[row["order_id"], row["input_id"]] = row
    legacy_links = defaultdict(set)
    legacy_taps = [(key, row["at"]) for key, row in inputs.items()
                   if row.get("operation", row.get("action")) == "tap"
                   and row.get("phase") == "army selection"
                   and tuple(row.get("position", row.get("args", ()))) == LEGACY_SEND_POSITION]
    for order_id, stages in saved.items():
        if exact_links[order_id]:
            continue
        order = next(iter(stages.values()))
        for key, at in legacy_taps:
            if 0 <= at - order["attempted_at"] <= 1:
                legacy_links[order_id].add(key)
    associations = Counter(key for linked in (*exact_links.values(), *legacy_links.values()) for key in linked)
    orders = {}
    by_commander = defaultdict(Counter)
    for key, stages in saved.items():
        row = next(iter(stages.values()))
        group = by_commander[name_key(row["commander"])]
        battle = battle_by_order.get(key)
        matches = exact_links[key] or legacy_links[key]
        linked = next(iter(matches)) if len(matches) == 1 else None
        input_id = linked if linked is not None and associations[linked] == 1 else None
        result = inputs[input_id].get("result") if input_id else None
        source = submission_sources.get((key, input_id), {})
        confirmed = bool(battle or "outbound" in stages or "return" in stages)
        returned = "return" in stages or stages.get("battle", {}).get("report_checked_at") is not None
        flags = {"attempted": result in ("sent", "unconfirmed") or confirmed,
                 "sent": result == "sent" or confirmed, "confirmed": confirmed,
                 "outbound_confirmed": "outbound" in stages, "return_observed": returned,
                 "awaiting_input_evidence": not confirmed and result not in ("sent", "unconfirmed")}
        for status, met in flags.items():
            group[status] += int(met)
        if battle:
            group[battle["result"]] += 1
        orders[key] = {"commander": row["commander"], "attempted_at": row["attempted_at"],
                       "coordinates": row["coordinates"], "mob": row.get("mob"), "level": row["level"],
                       "plan_revision": row.get("plan_revision"), "session_id": row.get("session_id"),
                       "run_id": source.get("run_id"), "runner_revision": source.get("revision"),
                       "input_id": input_id,
                       "input_basis": ("linked_input" if exact_links[key] else "unique_legacy_send_trace")
                       if input_id else None, "stages": sorted(stages), "battle_id": battle["id"] if battle else None,
                       **flags}
    for name, counts in by_commander.items():
        matches = [battle for battle in completed.values() if name_key(battle["commander"]) == name]
        counts.update({outcome: 0 for outcome in OUTCOMES})
        by_commander[name] = {
            **counts, "name": next(row["commander"] for row in orders.values() if name_key(row["commander"]) == name),
            "rewards": {key: tally(row["rewards"][key] for row in matches) for key in REWARDS},
            **{key: tally(row[key] for row in matches) for key in ("losses", "wounded", "dead")},
        }
    rewards = {key: tally(row["rewards"][key] for row in completed.values()) for key in REWARDS}
    drops = sum((row["rewards"]["mathom_coins"] or 0) > 0 for row in completed.values())
    coins, gems = rewards["mathom_coins"], rewards["gems"]
    baseline = list(ledger.observations("baseline.report"))
    if baseline:
        prior = baseline[-1][2]
    else:
        prior = max((row for _, _, row in ledger.observations("run") if updated_at(row) < start),
                    key=updated_at, default=None)
    if prior:
        prior_battles = {key: row for key, row in battles.items()
                         if row["session_id"] == prior["session_id"]
                         and row["attempted_at"] < start and row["reported_at"] < start}
        baseline_report = {
            "session_id": prior["session_id"], "revision": prior["revision"], "updated": prior["updated"],
            "verified_session": prior.get("verified_session"),
            "reconciled_battles": len(prior_battles), "battle_ids": sorted(prior_battles),
        }
    else:
        baseline_report = None
    maintenance = {}
    for stored_key, verified_at, row in ledger.observations("maintenance"):
        if in_window(verified_at) and in_window(row["at"]):
            key = maintenance_identity(row)
            # Older collectors stored the same verified receipt under a different key.
            if stored_key == key or key not in maintenance:
                maintenance[key] = row
    runs = sorted((row for _, _, row in ledger.observations("run") if in_window(updated_at(row))), key=updated_at)
    actions = runs[-1]["actions"] if runs else {}
    verified = {"sweep": len(completed), **dict(Counter(row["kind"] for row in maintenance.values()))}
    recall = [row for row in maintenance.values() if row["kind"] == "recall_speedup"]
    levies = [row for row in maintenance.values() if row["kind"] == "levy"]
    return {
        "window": {**window, "as_of": end, "elapsed_seconds": elapsed},
        "collector": ledger.meta("collector"),
        "coverage": {
            "first_collected_at": ledger.meta("first_capture"),
            "latest_runner_update": ledger.meta("latest_runner_update"),
            "observer_gaps": [row for _, at, row in ledger.observations("observer.observer_gap") if in_window(at)],
            "source_errors": [row for _, at, row in ledger.observations("source.failure") if in_window(at)],
            "ambiguous_battle_ids": conflicts,
            "order_ids_without_input_or_game_proof": [key for key, row in orders.items()
                                                     if row["awaiting_input_evidence"]],
        },
        "baseline": baseline_report,
        "prior_orders_reported_in_window": [key for key, row in battles.items()
                                            if row["attempted_at"] < start and in_window(row["reported_at"])],
        "runs": runs, "orders": orders, "battles": completed, "commanders": dict(by_commander),
        "features": {kind: {**actions.get(kind, {}), "verified_receipts_in_window": verified.get(kind, 0)}
                     for kind in FEATURES},
        "totals": {
            "verified_battles": len(completed),
            "outcomes": {outcome: sum(row["result"] == outcome for row in completed.values()) for outcome in OUTCOMES},
            **{key: tally(row[key] for row in completed.values()) for key in ("losses", "wounded", "dead")},
            "rewards": rewards,
            "peak_observed_outbound": max((row["count"] for _, at, row in ledger.observations("concurrency.sample")
                                           if in_window(at)), default=None),
        },
        "premium": {
            "mathom_drop_battles": drops if coins["observed"] else None,
            "mathom_observed_battles": coins["observed"],
            "mathom_coins_per_observed_battle": coins["known_total"] / coins["observed"] if coins["observed"] else None,
            "observed_battles_per_mathom_coin": coins["observed"] / coins["known_total"] if coins["known_total"] else None,
            "gems_per_observed_battle": gems["known_total"] / gems["observed"] if gems["observed"] else None,
            "verified_gems_per_elapsed_hour": 3600 * gems["known_total"] / elapsed if gems["observed"] and elapsed else None,
            "verified_mathom_coins_per_elapsed_hour": 3600 * coins["known_total"] / elapsed
            if coins["observed"] and elapsed else None,
        },
        "maintenance": {
            "counts": dict(Counter(row["kind"] for row in maintenance.values())),
            "receipts": maintenance,
            "queued_for_treatment": tally(row.get("units") for row in maintenance.values() if row["kind"] == "heal"),
            "queued_for_training": tally(row.get("quantity") for row in maintenance.values()
                                         if row["kind"] == "training"),
            "recall_with_verified_zero_timer": sum(row["proof"].get("remaining_seconds") == 0 for row in recall),
            "owned_recall_items_consumed": dict(Counter(row["item"] for row in recall
                                                       if row.get("payment") != "gems" and row.get("item"))),
            "separate_gains": {"levy_gold": tally(row["proof"].get("gold") for row in levies)},
            "separate_spend": {
                "levy_gems": tally(row["proof"].get("gems_spent") for row in levies),
                "recall_gems": tally(row["proof"].get("gems_spent") for row in recall if row.get("payment") == "gems"),
                **{f"{kind}_resources": {key: tally((row.get("spend") or {}).get(key)
                                                    for row in maintenance.values() if row["kind"] == kind)
                                          for key in ("wood", "stone", "ore", "grain", "gold")}
                   for kind in ("heal", "training")},
            },
        },
        "performance": {
            "input": input_stats(inputs, start, end),
            "watchdogs": [row for _, at, row in ledger.observations("watchdog") if in_window(at)],
            "observer_blocked_inputs": sum(in_window(at) for _, at, _ in ledger.observations("observer.blocked_input")),
            "observed_screen_timeouts": sum(in_window(at) for stage in ("screen_observation_timeout", "screen_timeout")
                                            for _, at, _ in ledger.observations("observer.timing." + stage)),
        },
    }


def publish_report(ledger, path, at):
    report = summarize_ledger(ledger, at)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def telemetry_lines(folder):
    """Small dashboard read from the collector's last atomic report."""
    path = Path(os.environ.get("RTA_OVERNIGHT_REPORT", Path(folder) / ".tmp/overnight-summary.json"))
    try:
        with path.open(encoding="utf-8") as stream:
            report = json.load(stream)
        totals = report["totals"]
        premium = totals["rewards"]
        stamp = datetime.fromtimestamp(report["window"]["as_of"]).strftime("%H:%M:%S")
        started = datetime.fromtimestamp(report["window"]["start"]).strftime("%H:%M")
        lines = [f"Overnight since {started} · through {stamp} · {totals['verified_battles']} verified battles"]
        for field, label in (("mathom_coins", "Mathom coins"), ("gems", "Gems")):
            reward = premium[field]
            amount = reward["known_total"]
            lines.append(f"{label} · {amount:,} verified · {reward['unknown']} unreadable" if amount is not None
                         else f"{label} · no readable battle reward evidence")
        peak = totals["peak_observed_outbound"]
        if peak is not None:
            lines.append(f"Peak observed outbound marches · {peak}")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return ["Overnight report unavailable"]
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    collect = sub.add_parser("record", help="Collect from existing runner files")
    collect.add_argument("--source", type=Path, required=True)
    collect.add_argument("--ledger", type=Path, required=True)
    collect.add_argument("--start", type=wall_time, required=True)
    collect.add_argument("--end", type=wall_time)
    collect.add_argument("--follow", action="store_true")
    collect.add_argument("--publish", type=Path, help="Atomically refresh a shared JSON report")
    status = sub.add_parser("summary", help="Read a previously recorded ledger")
    status.add_argument("--ledger", type=Path, required=True)
    status.add_argument("--as-of", type=wall_time)
    args = parser.parse_args(argv)
    if args.mode == "summary":
        print(json.dumps(summarize(args.ledger, args.as_of), indent=2))
        return 0
    if (args.end is not None and args.end <= args.start) or not args.source.is_dir():
        parser.error("Provide a valid source directory and, if set, an end after the start")
    ledger = Ledger(args.ledger, args.start, args.end)
    try:
        collector = Collector(args.source, ledger)
        next_publish = 0
        while True:
            errors = collector.scan()
            now = time()
            finished = not args.follow or (args.end is not None and now >= args.end)
            if args.publish and (finished or now >= next_publish):
                try:
                    publish_report(ledger, args.publish, now)
                except OSError as error:
                    print(f"Summary could not be published: {error}", file=sys.stderr, flush=True)
                    if finished:
                        return 1
                else:
                    next_publish = now + 30
            if finished:
                return int(bool(errors))
            sleep(3 if args.end is None else min(3, max(0, args.end - time())))
    except KeyboardInterrupt:
        return 130
    finally:
        ledger.close()


if __name__ == "__main__":
    sys.exit(main())
