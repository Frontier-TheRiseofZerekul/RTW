"""Exercise rotation, runner restarts and exact report attribution with local evidence files."""

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from control import atomic_json
from overnight_telemetry import (Collector, LEGACY_SEND_POSITION, Ledger, order_identity, publish_report,
                                 summarize, telemetry_lines, wall_time)


START = wall_time("2027-01-02T04:27:00-06:00")
BINDING = {"serial": "fixture", "display": 0, "package": "fixture"}


def order(index, *, at=None):
    return {"attempted_at": START + index if at is None else at, "binding": BINDING, "commander": "Dáin Ironfoot",
            "level": 40, "coordinates": [900, index], "mob": "Marshal", "session_id": "fixture",
            "plan_revision": "target-plan"}


def receipt(index, *, row=None, rewards=None, losses=None):
    row = row or order(index)
    return {**row, "reported_at": row["attempted_at"] + 70, "result": "victory",
            "rewards": rewards or {}, "losses": losses}


class OvernightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "overnight.sqlite3"
        self.source = self.root / "runner"
        self.source.mkdir()
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": []})
        self.write("maintenance_receipts.json", {"receipts": []})
        self.runner("before", START - 20, baseline=5)

    def write(self, name, document):
        atomic_json(self.source / name, document)

    def runner(self, run, updated, *, baseline=0, peak=0, revision=None):
        self.write("report.json", {
            "updated": datetime.fromtimestamp(updated).strftime("%Y-%m-%d %H:%M:%S"),
            "run_id": run, "state": "scanning", "minutes_running": 1, "session_id": "fixture",
            "observer": {"run_id": run}, "runner_source": {"git_revision": revision or run},
            "confirmed_concurrency": peak, "effective_plan_revision": "target-plan",
            "verified_session": {"completed": baseline},
        })

    def scan(self, now=START + 100):
        ledger = Ledger(self.path, START, None)
        try:
            return Collector(self.source, ledger).scan(now)
        finally:
            ledger.close()

    def test_window_survives_runner_restart_and_receipt_rotation(self):
        prior = [receipt(index, row=order(index, at=START - 600 + index), rewards={"gems": 20})
                 for index in range(5)]
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": prior})
        self.assertEqual(self.scan(), {})
        first = [receipt(index, rewards={"gems": 0}) for index in range(1, 101)]
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": first})
        self.runner("first-runtime", START + 320, peak=4)
        self.assertEqual(self.scan(START + 320), {})

        second = [*first[-98:], receipt(101, rewards={"mathom_coins": 0, "gems": 90}),
                  receipt(102, rewards={"mathom_coins": 3, "fellowship_xp": 120})]
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": second})
        self.runner("second-runtime", START + 621, peak=1)
        self.assertEqual(self.scan(START + 621), {})
        report = summarize(self.path, START + 660)
        self.assertEqual(report["baseline"]["reconciled_battles"], 5)
        self.assertEqual(report["totals"]["verified_battles"], 102)
        self.assertEqual(report["totals"]["peak_observed_outbound"], 4)
        self.assertEqual(report["totals"]["rewards"]["gems"], {"known_total": 90, "observed": 101, "unknown": 1})
        self.assertEqual(report["totals"]["rewards"]["mathom_coins"],
                         {"known_total": 3, "observed": 2, "unknown": 100})
        self.assertEqual(report["premium"]["mathom_drop_battles"], 1)
        self.assertEqual(report["premium"]["mathom_coins_per_observed_battle"], 1.5)
        self.assertAlmostEqual(report["premium"]["observed_battles_per_mathom_coin"], 2 / 3)
        self.assertEqual(report["commanders"]["dain ironfoot"]["victory"], 102)
        self.assertEqual({row["revision"] for row in report["runs"]}, {"first-runtime", "second-runtime"})

    def test_exact_amendments_upgrade_missing_losses_and_conflicts_stay_unknown(self):
        old = receipt(1, rewards={"gems": 0, "mathom_coins": 0})
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": [old]})
        self.assertEqual(self.scan(), {})
        amended = {**old, "rewards": {"gems": 9, "mathom_coins": 0}, "losses": 7,
                   "casualties": {"wounded": 5, "dead": 2}}
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": [amended, amended]})
        self.assertEqual(self.scan(), {})
        report = summarize(self.path, START + 100)
        self.assertEqual(report["totals"]["verified_battles"], 1)
        self.assertIsNone(report["totals"]["rewards"]["gems"]["known_total"])
        self.assertEqual(report["totals"]["losses"]["known_total"], 7)
        self.assertEqual(report["totals"]["wounded"]["known_total"], 5)
        self.assertEqual(report["premium"]["mathom_coins_per_observed_battle"], 0)
        self.assertIsNone(report["premium"]["observed_battles_per_mathom_coin"])

    def test_exact_input_and_prior_window_reports_do_not_double_count(self):
        pending = order(1)
        prior = receipt(2, row=order(2, at=START - 30), rewards={"gems": 20})
        self.write("dispatch.json", {"pending": pending, "marches": [], "receipts": [prior]})
        feed = self.source / ".tmp/observer-feed"
        feed.mkdir(parents=True)
        evidence = feed / "events.jsonl"
        input_event = {"kind": "input", "time": START + 1.1, "input_id": "exact:1", "result": "sent",
                       "dispatch_order": pending, "ready_time": START + 1.09}
        evidence.write_text(json.dumps(input_event) + "\n", encoding="utf-8")
        self.assertEqual(self.scan(), {})
        report = summarize(self.path, START + 101)
        self.assertEqual(report["orders"][order_identity(pending)]["input_basis"], "linked_input")
        self.assertTrue(report["orders"][order_identity(pending)]["sent"])
        self.assertFalse(report["orders"][order_identity(pending)]["confirmed"])
        self.assertEqual(report["performance"]["input"]["inputs"], 1)
        self.assertEqual(len(report["prior_orders_reported_in_window"]), 1)
        self.assertEqual(report["totals"]["verified_battles"], 0)

        matched = receipt(1, row={**pending, "report_checked_at": START + 72}, rewards={"gems": 10})
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": [prior, matched]})
        self.assertEqual(self.scan(), {})
        report = summarize(self.path, START + 101)
        self.assertTrue(report["orders"][order_identity(pending)]["return_observed"])
        self.assertEqual(report["totals"]["rewards"]["gems"]["known_total"], 10)

    def test_input_manifest_and_legacy_trace_deduplicate_same_attempt(self):
        pending = order(1)
        legacy = {"at": START + 1.1, "phase": "army selection", "action": "tap",
                  "args": LEGACY_SEND_POSITION, "result": "unconfirmed", "input_id": "legacy:1", "dispatch_ms": 80}
        self.write("dispatch.json", {"pending": pending, "marches": [], "receipts": []})
        runtime = self.source / ".tmp"
        bundles = runtime / "decision-evidence"
        bundles.mkdir(parents=True)
        (runtime / "trace.jsonl.1").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        self.assertEqual(self.scan(), {})
        observed = summarize(self.path, START + 101)
        self.assertEqual(observed["orders"][order_identity(pending)]["input_basis"], "unique_legacy_send_trace")
        self.assertTrue(observed["orders"][order_identity(pending)]["attempted"])
        self.assertFalse(observed["orders"][order_identity(pending)]["sent"])
        with ZipFile(bundles / "dispatch-submitted.zip", "w") as archive:
            archive.writestr("manifest.json", json.dumps({"decision": {"order": pending, "input_id": "legacy:1"},
                                                        "inputs": [{**legacy, "mutation": True}]}))
        self.assertEqual(self.scan(), {})
        observed = summarize(self.path, START + 101)
        self.assertEqual(observed["orders"][order_identity(pending)]["input_basis"], "linked_input")
        self.assertEqual(observed["performance"]["input"]["inputs"], 1)
        self.assertEqual(observed["performance"]["input"]["adb_call"]["p95_ms"], 80)

    def test_maintenance_wallet_entries_are_separate_and_deduplicated(self):
        levy = {"kind": "levy", "binding": BINDING, "queue_id": "levy", "at": START + 1,
                "verified_at": START + 2, "proof": {"application_id": "receipt-1", "gold": 2000, "gems_spent": 2}}
        recall = {"kind": "recall_speedup", "binding": BINDING, "queue_id": "return", "at": START + 3,
                  "verified_at": START + 4, "payment": "gems",
                  "proof": {"application_id": "receipt-2", "gems_spent": 7}}
        self.write("maintenance_receipts.json", {"receipts": [levy, {**levy, "at": START + 1.1}, recall]})
        self.assertEqual(self.scan(), {})
        report = summarize(self.path, START + 101)
        maintenance = report["maintenance"]
        self.assertEqual(maintenance["counts"], {"levy": 1, "recall_speedup": 1})
        self.assertEqual(maintenance["separate_gains"]["levy_gold"]["known_total"], 2000)
        self.assertEqual(maintenance["separate_spend"]["recall_gems"]["known_total"], 7)
        self.assertIsNone(report["totals"]["rewards"]["gems"]["known_total"])

    def test_receipts_replayed_by_new_collector_keep_one_native_identity(self):
        treatment = {
            "kind": "heal", "binding": BINDING, "queue_id": "apothecary",
            "at": START + 1, "verified_at": START + 2, "spend": {"grain": 13516},
            "proof": {"job_id": "apothecary:1"},
        }
        levy = {
            "kind": "levy", "binding": BINDING, "queue_id": "gold_levy",
            "at": START + 3, "verified_at": START + 4,
            "proof": {"application_id": "levy:1", "gold": 34400, "gems_spent": 100},
        }
        ledger = Ledger(self.path, START, None)
        try:
            with ledger.db:
                for row in (treatment, levy):
                    ledger.retain("maintenance", "legacy:" + row["kind"], row["verified_at"], row, START + 100)
        finally:
            ledger.close()

        next_treatment = {
            **treatment, "at": START + 5, "verified_at": START + 6, "spend": {"grain": 4642},
            "proof": {"job_id": "apothecary:2"},
        }
        self.write("maintenance_receipts.json", {"receipts": [treatment, levy, next_treatment]})
        self.assertEqual(self.scan(), {})
        maintenance = summarize(self.path, START + 101)["maintenance"]
        self.assertEqual(maintenance["counts"], {"heal": 2, "levy": 1})
        self.assertEqual(maintenance["separate_spend"]["heal_resources"]["grain"]["known_total"], 18158)
        self.assertEqual(maintenance["separate_gains"]["levy_gold"]["known_total"], 34400)
        self.assertEqual(maintenance["separate_spend"]["levy_gems"]["known_total"], 100)

    def test_current_fort_availability_is_retained_under_the_native_plan_schema(self):
        self.runner("fort-observation", START + 20)
        report = json.loads((self.source / "report.json").read_text(encoding="utf-8"))
        report["effective_plan"] = {"forts": {"enabled": True}}
        report["forts"] = {"enabled": True, "transfer_adapter": "unavailable",
                           "catalog": {"revision": "target-plan", "state": "land overview verified"}}
        self.write("report.json", report)
        self.assertEqual(self.scan(), {})
        overnight = summarize(self.path, START + 101)
        self.assertTrue(overnight["runs"][-1]["effective_plan"]["forts"]["enabled"])
        fort = overnight["features"]["forts"]
        self.assertEqual(fort["state"], "Unavailable")
        self.assertFalse(fort["supported"])
        self.assertEqual(fort["subjects"]["Native land list"], "land overview verified")
        self.assertEqual(fort["verified_receipts_in_window"], 0)

    def test_incomplete_optional_publication_returns_an_availability_message(self):
        path = self.root / "incomplete.json"
        atomic_json(path, {"window": {"start": START, "as_of": START + 5},
                           "totals": {"verified_battles": 0, "rewards": {}}})
        with patch.dict("os.environ", {"RTA_OVERNIGHT_REPORT": str(path)}):
            self.assertEqual(telemetry_lines(self.source), ["Overnight report unavailable"])

    def test_invalid_source_cannot_erase_prior_records_and_dashboard_has_window(self):
        complete = receipt(1, rewards={"gems": 0})
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": [complete]})
        self.assertEqual(self.scan(), {})
        self.write("dispatch.json", {"pending": None, "marches": [], "receipts": [complete, {"result": "victory"}]})
        self.assertIn("dispatch.json", self.scan())
        summary = self.root / "shared.json"
        ledger = Ledger(self.path)
        try:
            publish_report(ledger, summary, START + 102)
        finally:
            ledger.close()
        with patch.dict("os.environ", {"RTA_OVERNIGHT_REPORT": str(summary)}):
            lines = telemetry_lines(self.root)
        self.assertIn("1 verified battles", lines[0])
        self.assertIn("Gems · 0 verified", lines[2])
        self.assertEqual(len(summarize(self.path, START + 102)["coverage"]["source_errors"]), 1)
