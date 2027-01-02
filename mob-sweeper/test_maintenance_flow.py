"""Exercise exact maintenance transitions using simulated observations and a real local journal."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from control import ControlChanged, ObserverUnavailable, atomic_json, read_object, validate_plan
from maintenance import formation_replacement_options, fort_reinforcement_plan
from maintenance_flow import LEVY_QUEUE, MaintenanceFlow, confirmation, empty_totals, proposal


BINDING = ["fixture", "game", 0]
PLAN = validate_plan({
    "session_id": "test",
    "selection": {"include": ["Balin"], "exclude": ["Bilbo"]},
    "refill": {"enabled": True, "reserves": {"Militia": 4}, "max_units_per_session": 4},
    "troops": {"manual": {"Militia": 5}},
    "training": {"enabled": True, "queues": ["upper_left"], "quantities": {"Militia": 4},
                 "max_spend": {"grain": 12}, "max_units": 4, "resource_reserves": {"grain": 47}},
    "apothecary": {"enabled": True, "threshold_percent": 95, "max_resource_spend": {"grain": 20},
                   "reserves": {"grain": 40}, "speedups": {"enabled": True, "keep_items": 2, "max_items_per_session": 1}},
})

TRAINING = {"ready": True, "job": {"id": "upper_left", "state": "free", "job_id": "prior"},
            "stock": {"Militia": 7}, "resources": {"grain": 59}, "demand": {},
            "recipes": {"Militia": {"grain": 3}},
            "preview": {"troop": "Militia", "quantity": 4, "spend": {"grain": 12}}}
TRAINING_PROOF = {"job": {"id": "upper_left", "state": "busy", "job_id": "next", **TRAINING["preview"]}}
REFILL = {"ready": True, "commander": "Balin", "army": {"militia": 2}, "stock": {"militia": 7},
          "capacity": 5, "command_cost": {"militia": 1}, "eligible": ["militia"],
          "complete_roster": True, "in_town": True, "selection": {"militia": 3}}
REFILL_PROOF = {"saved": True, "commander": "Balin", "capacity": 5, "army": {"militia": 5}, "stock": {"militia": 4}}
HEAL = {"ready": True, "job": {"id": "heal-1", "state": "free"}, "used": 192.1, "capacity": 200,
        "selection": {"Militia": 2}, "wounded": {"Militia": 9}, "duration_seconds": 10,
        "heal_cost": {"grain": 8}, "resources": {"grain": 48}}
HEAL_PROOF = {"job": {"id": "heal-1", "state": "busy", "job_id": "new-heal", "selection": {"Militia": 2},
                       "spend": {"grain": 8}}}
SPEEDUP = {"ready": True, "job": HEAL_PROOF["job"], "used": 192.1, "capacity": 200, "remaining_seconds": 80,
           "item": "Heal 1m", "owned_speedups": 3, "uses_owned_item": True, "item_seconds": 60}
SPEEDUP_PROOF = {"job": HEAL_PROOF["job"], "owned_speedups": 2,
                 "applied": {"id": "action-1", "job_id": "new-heal", "item": "Heal 1m", "seconds": 60}}
LEVY = {"ready": True, "job": {"id": LEVY_QUEUE, "state": "free"}, "offer_id": "observed-reset-window",
        "claims_remaining": 4, "free_gold": 1250, "free_cost_gems": 0,
        "double_gold": 2500, "double_cost_gems": 10, "gems_owned": 40}
LEVY_POLICY = {"enabled": True, "max_claims_per_session": 1, "double_with_gems": True,
               "max_gems_per_claim": 10, "max_gems_per_session": 10, "gem_reserve": 30}


class FixtureDriver:
    def __init__(self, test, kind, preview, proof):
        self.test, self.kinds, self.frame, self.proof = test, {kind}, preview, proof
        self.inputs = []
        self.observations = []
        self.failure = None

    def observe(self, kind, subject):
        self.observations.append((kind, subject))
        if self.frame is None:
            return None
        clock = self.test.now if hasattr(self.test, "now") else self.test.clock
        return {"observed_at": clock, **deepcopy(self.frame)}

    def return_to_sweep(self, check_control):
        check_control()
        return True

    def submit(self, kind, intent):
        self.test.assertEqual(read_object(self.test.path, {})["pending"], intent)
        self.inputs.append(kind)
        self.frame = self.proof
        if self.failure:
            raise self.failure


class FlowTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "maintenance_receipts.json"
        self.clock = 100

    def journal(self, binding=BINDING):
        return MaintenanceFlow(self.path, binding, lambda: self.clock)

    def step(self, kind, driver, control=lambda: None):
        return self.journal().step(kind, PLAN, "revision-a", driver, control)

    def test_training_spend_caps_are_optional_and_independent_of_resource_reserves(self):
        plan = deepcopy(PLAN)
        plan["training"].pop("max_spend")
        plan = validate_plan(plan)
        quote = {"troop": "Militia", "quantity": 4, "spend": {"grain": 12, "ore": 8}}
        observed = {**TRAINING, "resources": {"grain": 59, "ore": 8}, "preview": quote,
                    "recipes": {"Militia": {"grain": 3, "ore": 2}}}
        native = {**observed, "verified_ui": True, "training_duration_seconds": 60,
                  "training_stock_before": 7, "training_position": [.25, .4]}
        totals = empty_totals()
        totals["training_spend"] = {"grain": 20_000, "ore": 20_000}
        for candidate in (observed, native):
            with self.subTest(native=candidate.get("verified_ui", False)):
                self.assertEqual(proposal("training", plan, candidate, totals)["spend"], quote["spend"])
                limited = deepcopy(plan)
                limited["training"]["max_spend"] = {"grain": 20_011}
                self.assertIsNone(proposal("training", limited, candidate, totals))
                limited["training"]["max_spend"]["grain"] += 1
                self.assertEqual(proposal("training", limited, candidate, totals)["spend"], quote["spend"])
                self.assertIsNone(proposal("training", plan, {**candidate, "resources": {"grain": 58, "ore": 8}}, totals))
                self.assertIsNone(proposal("training", plan, {**candidate, "resources": {"grain": 59}}, totals))

    def test_isolated_receipt_recovers_native_evidence_without_changing_an_unrelated_pending_action(self):
        trainer = FixtureDriver(self, "training", TRAINING, None)
        flow = self.journal()
        self.assertEqual(flow.step("training", PLAN, "revision-a", trainer, lambda: None, subject="upper_left"),
                         "pending maintenance has no exact receipt")
        captured = self.clock + 3
        self.clock += 45
        flow.reconcile(trainer)
        self.assertTrue(flow.isolate_pending())
        isolated, = flow.data["unresolved"]
        healer = FixtureDriver(self, "heal", HEAL, None)
        flow.step("heal", PLAN, "revision-b", healer, lambda: None)
        pending = flow.pending
        self.assertIsNotNone(pending)
        flow = self.journal()
        accepted = {**TRAINING_PROOF, "observed_at": captured}
        wrong = {**accepted, "job": {**accepted["job"], "id": "upper_right"}}
        self.assertNotEqual(flow.reconcile_isolated_receipt(isolated, wrong, evidence_id="saved-frame"), "maintenance verified")
        self.assertEqual(flow.data["unresolved"], [isolated])
        self.assertEqual(flow.reconcile_isolated_receipt(isolated, accepted, evidence_id="saved-frame"), "maintenance verified")
        flow = self.journal()
        self.assertEqual(flow.pending, pending)
        self.assertEqual(flow.data["unresolved"], [])
        self.assertEqual(flow.totals("test")["training_spend"], {"grain": 12})
        self.assertEqual(flow.budget_totals("test")["training_spend"], {"grain": 12})
        receipt, = flow.data["receipts"]
        self.assertEqual(receipt["verified_at"], captured)
        self.assertEqual(receipt["proof"]["retained_evidence_id"], "saved-frame")
        self.assertNotEqual(flow.reconcile_isolated_receipt(isolated, accepted, evidence_id="saved-frame"), "maintenance verified")
        self.assertEqual(trainer.inputs, ["training"])
        self.assertEqual(healer.inputs, ["heal"])

    def test_barracks_acceptance_schedules_one_fresh_queue_check_without_a_countdown(self):
        preview = {**TRAINING, "verified_ui": True, "training_duration_seconds": 4100,
                   "training_stock_before": 7, "training_position": [.25, .4]}
        accepted = {"accepted_quote": True, "native_training_notice": True,
                    "job": {**TRAINING_PROOF["job"], "remaining_seconds": None},
                    "next_training_check_at": self.clock + 4100}
        driver = FixtureDriver(self, "training", preview, accepted)
        flow = self.journal()
        result = flow.step("training", PLAN, "revision-a", driver, lambda: None, subject="upper_left")
        self.assertEqual(result, "maintenance verified")
        receipt, = flow.data["receipts"]
        self.assertIsNone(receipt["proof"]["remaining_seconds"])
        next_check = flow.next_check("test", "revision-a", "training", "upper_left")
        self.assertEqual(next_check["at"], self.clock + 4100)
        self.assertFalse(next_check.get("native_deadline", False))
        self.assertEqual(flow.totals("test")["trained"], {"Militia": 4})
        self.assertEqual(driver.inputs, ["training"])

    def test_unverified_training_holds_only_its_queue_and_allows_heal_after_restart(self):
        driver = FixtureDriver(self, "training", TRAINING, None)
        original = self.journal()
        self.assertEqual(original.step("training", PLAN, "revision-a", driver, lambda: None,
                                       subject="upper_left"), "pending maintenance has no exact receipt")
        self.assertFalse(original.isolate_pending())
        self.clock += 45
        self.assertEqual(original.reconcile(driver), "pending maintenance has no exact receipt")
        attempted = original.pending
        self.assertTrue(original.isolate_pending())

        restarted = self.journal()
        self.assertIsNone(restarted.pending)
        self.assertEqual(restarted.unresolved_for("training", "upper_left"), attempted)
        self.assertIsNone(restarted.unresolved_for("training", "upper_right"))
        self.assertEqual(restarted.totals("test")["training_spend"], {})
        self.assertEqual(restarted.budget_totals("test")["training_spend"], {"grain": 12})
        self.assertEqual(restarted.step("training", PLAN, "revision-a", driver, lambda: None,
                                        subject="upper_left"),
                         "earlier submission for this action still needs an exact receipt")
        self.assertEqual(driver.inputs, ["training"])

        healer = FixtureDriver(self, "heal", HEAL, HEAL_PROOF)
        self.assertEqual(restarted.step("heal", PLAN, "revision-a", healer, lambda: None), "maintenance verified")
        self.assertEqual(healer.inputs, ["heal"])
        self.assertEqual(self.journal().data["unresolved"], [attempted])

    def test_an_unverified_item_use_reserves_only_its_exact_return_job(self):
        plan = {**PLAN, "selection": {"include": ["Isildur"]}, "recall_speedups": {"enabled": True}}
        job = {"id": "return:isildur", "job_id": "return:old", "state": "returning", "remaining_seconds": 180,
               "origin": [120, 340], "destination": [500, 600]}
        item = "Recall Speed+ (5 minutes)"
        preview = {"ready": True, "job": job, "item": item, "commander": "Isildur", "owned_speedups": 9,
                   "item_seconds": 300, "eligible_items": {item: {"count": 9, "seconds": 300}},
                   "gem_cost": 0, "uses_owned_item": True}
        old = FixtureDriver(self, "recall_speedup", preview, None)
        flow = self.journal()
        flow.step("recall_speedup", plan, "rev", old, lambda: None, subject="isildur")
        self.clock += 45
        flow.reconcile(old)
        self.assertTrue(flow.isolate_pending())
        restarted = self.journal()
        self.assertIsNotNone(restarted.unresolved_for("recall_speedup", "isildur", return_job="return:old"))
        self.assertIsNone(restarted.unresolved_for("recall_speedup", "isildur", return_job="return:new"))
        self.assertIsNone(restarted.unresolved_for("refill", "isildur"))
        self.assertEqual(restarted.budget_totals("test")["recall_speedups"], 1)

    def test_guardian_alias_cannot_bypass_refill_floors_or_split_stock(self):
        config = {"session_id": "test", "selection": {"include": ["Dáin Ironfoot"]},
                  "troops": {"manual": {"Guardians": 6600}},
                  "refill": {"enabled": True, "reserves": {"Guardians": 4300}, "max_units_per_session": 184}}
        observation = {"ready": True, "in_town": True, "complete_roster": True, "commander": "Dáin Ironfoot",
                       "capacity": 6600, "army": {"Guardian": 6416}, "stock": {"guardian": 4346},
                       "command_cost": {"Guardians": 1}, "eligible": ["Guardian"], "selection": {"Guardians": 184}}
        self.assertIsNone(proposal("refill", validate_plan(config), observation, empty_totals()))
        config["refill"]["reserves"]["Guardians"] = 4162
        plan = validate_plan(config)
        exact = proposal("refill", plan, observation, empty_totals())
        self.assertEqual(exact["allocation"], {"guardian": 184})
        self.assertIsNone(proposal("refill", plan, {**observation, "stock": {"Guardian": 4346, "Guardians": 4346}},
                                   empty_totals()))
        config["refill"]["reserves"]["Guardian"] = 0
        with self.assertRaisesRegex(ValueError, "repeats a troop type"):
            validate_plan(config)

    def test_refill_receipt_checks_alias_against_old_saved_intent_without_guessing(self):
        intent = {"kind": "refill", "commander": "Dáin Ironfoot", "capacity": 6600, "at": 100,
                  "army_before": {"guardians": 6416}, "stock_before": {"guardians": 4346},
                  "allocation": {"guardians": 184}}
        proof = {"saved": True, "commander": "Dáin Ironfoot", "capacity": 6600, "observed_at": 101,
                 "army": {"Guardian": 6600}, "stock": {"Guardian": 4162}}
        self.assertEqual(confirmation(intent, proof), {"army": {"guardian": 6600}})
        self.assertIsNone(confirmation(intent, {**proof, "stock": {"Guardian": 4163}}))
        self.assertIsNone(confirmation(intent, {**proof, "stock": {"Guardian": 4162, "Guardians": 4162}}))

    def test_refill_never_submits_149_guardians_for_a_100_guardian_plan(self):
        plan = validate_plan({"session_id": "test", "selection": {"include": ["Dáin Ironfoot"]},
                              "troops": {"manual": {"Guardian": 100}},
                              "refill": {"enabled": True, "reserves": {"Guardian": 4000},
                                         "max_units_per_session": 200}})
        preview = {**REFILL, "commander": "Dáin Ironfoot", "army": {}, "stock": {"Guardian": 4346},
                   "capacity": 6600, "command_cost": {"Guardian": 1}, "eligible": ["Guardian"]}
        self.assertEqual(proposal("refill", plan, {**preview, "selection": {"Guardian": 100}},
                                  empty_totals())["allocation"], {"guardian": 100})
        driver = FixtureDriver(self, "refill", {**preview, "selection": {"Guardian": 149}}, None)
        flow = self.journal()
        flow.step("refill", plan, "revision", driver, lambda: None, subject="dain ironfoot")
        self.assertIsNone(flow.pending)
        self.assertEqual(driver.inputs, [])
        self.assertEqual(flow.totals("test")["refill_units"], 0)

    def test_native_refill_records_only_the_matching_gain_and_never_repeats(self):
        commander = "Dáin Ironfoot"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}})
        before = {"native": True, "ready": True, "in_town": True, "commander": commander,
                  "capacity": 66, "command_used": 55, "troop_count": 5464,
                  "positioned_stock": {"Guardian": 5482}, "positioned_cost": {"Guardian": 1}}
        after = {"in_town": True, "commander": commander, "capacity": 66, "command_used": 66, "troop_count": 6600}
        driver = FixtureDriver(self, "refill", before, {**after, "troop_count": 5464})
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="dain ironfoot"),
                         "pending maintenance has no exact receipt")
        self.assertEqual(flow.pending["max_gain"], 1136)
        self.assertEqual(flow.totals("test")["refill_units"], 0)
        driver.frame = {**after, "commander": "Balin"}
        restarted = self.journal()
        self.assertEqual(restarted.reconcile(driver), "pending maintenance has no exact receipt")
        driver.frame = {**after, "command_used": 60, "troop_count": 6000}
        self.assertEqual(restarted.reconcile(driver), "maintenance verified")
        self.assertEqual(driver.inputs, ["refill"])
        self.assertEqual(restarted.totals("test")["refill_units"], 536)
        self.assertIs(restarted.data["receipts"][-1]["proof"]["full"], False)

        for change in ({"refill": {"enabled": False}},
                       {"troops": {"commanders": {commander: {"manual": {"Guardian": 6600}}}}},
                       {"refill": {"enabled": True, "reserves": {"Guardian": 4500}, "max_units_per_session": 1200}},
                       {"refill": {"enabled": True, "reserves": {"Guardian": 1}, "max_units_per_session": 1100}}):
            with self.subTest(change=change):
                self.assertIsNone(proposal("refill", validate_plan({**plan, **change}), before, empty_totals()))
        for change in ({"positioned_stock": {"Guardian": 0}}, {"positioned_stock": {}}, {"in_town": False},
                       {"command_used": 66}, {"troop_count": None}):
            with self.subTest(change=change):
                self.assertIsNone(proposal("refill", plan, {**before, **change}, empty_totals()))
        native_control = {**before, "native_control_verified": True, "positioned_stock": {}}
        with_floor = validate_plan({**plan, "refill": {"reserves": {"Guardian": 1}}})
        self.assertIsNone(proposal("refill", with_floor, native_control, empty_totals()))

    def test_native_refill_receipt_keeps_game_readback_even_above_internal_estimate(self):
        commander = "Fixture Commander"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}})
        before = {"native": True, "ready": True, "in_town": True, "commander": commander,
                  "capacity": 66, "command_used": 65, "troop_count": 6599,
                  "positioned_stock": {"Guardian": 200}, "positioned_cost": {"Guardian": 1}}
        after = {"in_town": True, "commander": commander, "capacity": 66, "command_used": 66, "troop_count": 6601}
        driver = FixtureDriver(self, "refill", before, after)
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="fixture commander"),
                         "maintenance verified")
        self.assertIsNone(flow.pending)
        self.assertEqual(driver.inputs, ["refill"])
        self.assertEqual(flow.totals("test")["refill_units"], 2)
        proof = flow.data["receipts"][-1]["proof"]
        self.assertTrue(proof["exceeds_estimated_gain"])
        self.assertEqual(proof["troop_count"], 6601)

    def test_native_auto_uses_exact_positive_troops_when_the_command_gauge_displays_zero(self):
        commander = "Fixture Commander"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}})
        before = {"native": True, "ready": True, "in_town": True, "commander": commander,
                  "capacity": 72, "command_used": 0, "troop_count": 1, "native_control_verified": True}
        self.assertIsNone(proposal("refill", plan, {**before, "troop_count": 0}, empty_totals()))
        after = {**before, "command_used": 1, "troop_count": 100}
        driver = FixtureDriver(self, "refill", before, None)
        result = self.journal().step("refill", plan, "revision", driver, lambda: None, subject="fixture commander")
        self.assertEqual(result, "pending maintenance has no exact receipt")
        self.assertEqual(self.journal().pending["command_before"], 0)
        driver.frame = after
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        self.assertEqual(self.journal().totals("test")["refill_units"], 99)
        self.assertEqual(driver.inputs, ["refill"])

    def test_native_auto_refills_zero_troops_when_an_original_slot_and_control_are_verified(self):
        commander = "Fixture Commander"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}})
        before = {"native": True, "ready": True, "in_town": True, "commander": commander,
                  "capacity": 72, "command_used": 0, "troop_count": 0, "formations": 1,
                  "native_control_verified": True}
        self.assertIsNone(proposal("refill", plan, {**before, "formations": 0}, empty_totals()))
        self.assertIsNone(proposal("refill", plan, {**before, "native_control_verified": False}, empty_totals()))
        driver = FixtureDriver(self, "refill", before, None)
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="fixture commander"),
                         "pending maintenance has no exact receipt")
        self.assertEqual(flow.pending["troops_before"], 0)
        driver.frame = {**before, "troop_count": 7200, "command_used": 72}
        self.assertEqual(flow.reconcile(driver), "maintenance verified")
        self.assertEqual(flow.totals("test")["refill_units"], 7200)
        self.assertEqual(driver.inputs, ["refill"])

    def test_native_refill_uses_actual_gain_when_capacity_estimate_is_zero(self):
        commander = "Dáin Ironfoot"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}})
        before = {"native": True, "ready": True, "in_town": True, "commander": commander,
                  "capacity": 66, "command_used": 65, "troop_count": 6600,
                  "positioned_stock": {"Guardian": 5482}, "positioned_cost": {"Guardian": 1}}
        after = {**before, "command_used": 66, "troop_count": 6620}
        driver = FixtureDriver(self, "refill", before, after)
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="dain ironfoot"),
                         "maintenance verified")
        self.assertEqual(flow.totals("test")["refill_units"], 20)
        self.assertEqual(flow.data["receipts"][-1]["proof"]["estimated_max_gain"], 0)
        self.assertEqual(driver.inputs, ["refill"])

    def test_unknown_refill_exposure_survives_restart_and_only_blocks_a_capped_refill(self):
        config = {"session_id": "test", "selection": {"include": ["Balin", "Dáin Ironfoot"]}}
        uncapped = validate_plan(config)
        before = {"native": True, "ready": True, "in_town": True, "commander": "Balin",
                  "capacity": 66, "command_used": 56, "troop_count": 5600,
                  "positioned_stock": {"Guardian": 6000}}
        first = FixtureDriver(self, "refill", before, None)
        flow = self.journal()
        self.assertEqual(flow.step("refill", uncapped, "revision-a", first, lambda: None, subject="balin"),
                         "pending maintenance has no exact receipt")
        self.assertIsNone(flow.pending["max_gain"])
        self.clock += 45
        self.assertEqual(flow.reconcile(first), "pending maintenance has no exact receipt")
        self.assertTrue(flow.isolate_pending())

        restarted = self.journal()
        self.assertIsNotNone(restarted.unresolved_for("refill", "Balin"))
        self.assertEqual(restarted.totals("test")["refill_units"], 0)
        self.assertTrue(restarted.budget_totals("test")["refill_quantity_unverified"])
        self.assertFalse(restarted.budget_totals("another-session").get("refill_quantity_unverified"))
        self.assertEqual(restarted.step("refill", uncapped, "revision-a", first, lambda: None, subject="balin"),
                         "earlier submission for this action still needs an exact receipt")
        self.assertEqual(first.inputs, ["refill"])

        second_before = {**before, "commander": "Dáin Ironfoot", "positioned_cost": {"Guardian": 1}}
        second_after = {**second_before, "command_used": 66, "troop_count": 6600}
        second = FixtureDriver(self, "refill", second_before, second_after)
        capped = validate_plan({**config, "refill": {"enabled": True, "reserves": {"Guardian": 1},
                                                    "max_units_per_session": 1500}})
        restarted.step("refill", capped, "revision-b", second, lambda: None, subject="dain ironfoot")
        self.assertEqual(second.inputs, [])
        self.assertEqual(restarted.step("refill", uncapped, "revision-c", second, lambda: None, subject="dain ironfoot"),
                         "maintenance verified")
        self.assertEqual(second.inputs, ["refill"])
        self.assertEqual(restarted.totals("test")["refill_units"], 1000)


    def test_fort_refill_keeps_an_empty_original_slot_with_two_replacements(self):
        army = {"A": 0, "B": 20, "C": 30}
        stock = {"A": 0, "B": 0, "C": 0, "D": 100, "E": 100}
        costs = {"A": 1, "B": 1, "C": 1, "D": 2, "E": 1}
        policy = {"include": ["D", "E"], "auto_fill": True}
        draft = fort_reinforcement_plan(policy, 300, army, stock, costs, ["D", "E"], None, 3)
        self.assertEqual(draft, {"anchor": "a", "remove": {"b": 20, "c": 30},
                                 "allocation": {"d": 100, "e": 100}, "formation": {"a": 0, "d": 100, "e": 100}})
        plan = validate_plan({"session_id": "test", "troops": policy, "selection": {"include": ["Balin"]}})
        # The displayed draft and accepted formation govern when the native fill is partial.
        observed = {"native_fort": True, "ready": True, "in_town": False, "commander": "Balin", "fort": [100, 200],
                    "complete_roster": True, "reinforce_enabled": True, "capacity": 300, "formation_slots": 3,
                    "army": army, "stock": stock, "command_cost": {}, "eligible": ["D", "E"],
                    "selection": {"D": 75, "E": 80}, "retained_slot": "A", "formation_draft": {"A": 0, "D": 75, "E": 80}}
        proof = {"native_saved": True, "commander": "Balin", "fort": [100, 200], "army": observed["formation_draft"],
                 "stock": {"B": 20, "C": 30, "D": 25, "E": 20}}
        driver = FixtureDriver(self, "refill", observed, {**proof, "fort": [100, 201]})
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="balin"),
                         "pending maintenance has no exact receipt")
        self.assertEqual(flow.pending["anchor"], "a")
        for bad in ({"stock": {"B": 19, "C": 30, "D": 25, "E": 20}},
                    {"army": {"D": 75, "E": 80}}):
            driver.frame = {**proof, **bad}
            self.assertEqual(self.journal().reconcile(driver), "pending maintenance has no exact receipt")
        driver.frame = proof
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        self.assertEqual(self.journal().totals("test")["refill_units"], 155)
        self.assertEqual(driver.inputs, ["refill"])
        for bad in ({"retained_slot": "D"}, {"formation_draft": {"D": 75, "E": 80}},
                    {"stock": {name: count for name, count in stock.items() if name != "B"}},
                    {"reinforce_enabled": False}, {"complete_roster": False}):
            with self.subTest(bad=bad):
                self.assertIsNone(proposal("refill", plan, {**observed, **bad}, empty_totals()))

    def test_native_outfit_replaces_depleted_or_excluded_troops_with_an_exact_receipt(self):
        commander = "Fixture Commander"
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]},
                              "troops": {"exclude": ["Eagles"], "manual": {"Guardian": 50},
                                         "reserves": {"Guardian": 20}, "global_reserve": 46}})
        observed = {"native_outfit": True, "ready": True, "in_town": True, "commander": commander,
                    "complete_roster": True, "outfit_enabled": True, "capacity": 60, "formation_slots": 3,
                    "army": {"Eagles": 2, "Dunedain": 10}, "stock": {"Eagles": 2, "Dunedain": 22, "Guardians": 70},
                    "eligible": ["Guardian", "Herald"], "selection": {"Guardian": 50},
                    "formation_draft": {"Dunedain": 10, "Guardians": 50}}
        receipt = {"native_saved": True, "commander": commander, "in_town": True,
                   "army": {"Dunedain": 10, "Guardian": 50},
                   "stock": {"Eagles": 4, "Guardians": 20, "Dunedain": 999}}
        driver = FixtureDriver(self, "refill", observed, {**receipt, "stock": {"Eagles": 3, "Guardian": 20}})
        flow = self.journal()
        self.assertEqual(flow.step("refill", plan, "revision", driver, lambda: None, subject="fixture commander"),
                         "pending maintenance has no exact receipt")
        self.assertEqual(flow.pending["allocation"], {"guardian": 50})
        self.assertEqual(flow.pending["removed_slots"], {"eagles": 2})
        self.assertEqual(flow.pending["stock_after"], {"eagles": 4, "guardian": 20})
        for wrong_state in ({"in_town": False}, {"commander": "Other Commander"},
                            {"army": {"Dunedain": 9, "Guardian": 50}}):
            driver.frame = {**receipt, **wrong_state}
            self.assertEqual(self.journal().reconcile(driver), "pending maintenance has no exact receipt")
        driver.frame = receipt
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        restarted = self.journal()
        self.assertEqual(restarted.totals("test")["refill_units"], 50)
        self.assertEqual(restarted.data["receipts"][0]["proof"]["stock"], {"eagles": 4, "guardian": 20})
        self.assertEqual(driver.inputs, ["refill"])
        for bad in ({"native_fort": True}, {"outfit_enabled": False}, {"complete_roster": False},
                    {"selection": {"Guardian": 49}, "formation_draft": {"Dunedain": 10, "Guardian": 49}},
                    {"selection": {"Guardian": 50, "Herald": 1},
                     "stock": {**observed["stock"], "Herald": 500},
                     "formation_draft": {"Dunedain": 10, "Guardian": 50, "Herald": 1}},
                    {"stock": {"Dunedain": 22, "Guardian": 70}},
                    {"stock": {"Eagles": 2, "Dunedain": 22, "Guardians": 69}}):
            with self.subTest(bad=bad):
                self.assertIsNone(proposal("refill", plan, {**observed, **bad}, empty_totals()))

    def test_empty_outfit_uses_three_configured_types_with_partial_reserve_evidence(self):
        commander = "Fixture Commander"
        troops = {"include": ["Guardian", "Herald", "Dúnedain"], "exclude": ["Mûmakil"], "auto_fill": True,
                  "manual": {"Guardian": 300}, "reserves": {"Guardian": 20, "Herald": 5, "Dunedain": 10}}
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]},
                              "troops": {"commanders": {commander: troops}}})
        stock = {"Guardians": 325, "Herald": 58, "Dúnedain": 140, "Mûmakil": 80}
        choices = formation_replacement_options(troops, {}, stock, stock, 3)
        self.assertEqual(choices, {"anchor": None, "retained": {}, "remove": {},
                                   "available": {"guardian": 305, "herald": 53, "dunedain": 130}})
        empty_slot = {"Knight": 0}
        choices = formation_replacement_options(troops, empty_slot, stock, stock, 3)
        self.assertEqual(choices["remove"], {"knight": 0})
        declined = {**stock, "Guardians": 319}
        with self.assertRaisesRegex(ValueError, "required stock"):
            formation_replacement_options(troops, {}, declined, declined, 3)
        selection = {"Guardian": 300, "Herald": 12, "Dúnedain": 35}
        observed = {"ready": True, "native_outfit": True, "in_town": True, "commander": commander,
                    "formation_complete": True, "complete_roster": False, "outfit_enabled": True,
                    "capacity": 10, "formation_slots": 3, "army": empty_slot, "stock": stock, "eligible": list(stock),
                    "selection": selection, "formation_draft": selection}
        receipt = {"native_saved": True, "commander": commander, "in_town": True, "army": selection,
                   "stock": {"Guardian": 25, "Herald": 46, "Dúnedain": 105}}
        for bad in ({"formation_complete": False}, {"formation_draft": {"Guardian": 300, "Dúnedain": 35}},
                    {"stock": {troop: count for troop, count in stock.items() if troop != "Herald"}}):
            with self.subTest(bad=bad):
                self.assertIsNone(proposal("refill", plan, {**observed, **bad}, empty_totals()))
        driver = FixtureDriver(self, "refill", observed, receipt)
        result = self.journal().step("refill", plan, "revision", driver, lambda: None, subject="fixture commander")
        self.assertEqual(result, "maintenance verified")
        self.assertEqual(self.journal().data["receipts"][-1]["proof"]["stock"], {"guardian": 25, "herald": 46, "dunedain": 105})
        self.assertEqual(self.journal().totals("test")["refill_units"], 347)
        self.assertEqual(driver.inputs, ["refill"])

    def test_outfit_falls_back_when_existing_reserve_is_protected(self):
        commander = "Fixture Commander"
        troops = {"auto_fill": True, "include": ["Herald", "Dúnedain"],
                  "reserves": {"Knight": 50, "Guardian": 20}}
        plan = validate_plan({"session_id": "test", "selection": {"include": [commander]}, "troops": troops})
        original = {"Knight": 784, "Herald": 25, "Dúnedain": 50}
        stock = {"Knight": 50, "Herald": 25, "Dúnedain": 0, "Guardian": 100}
        choices = formation_replacement_options(troops, original, stock, stock, 3)
        self.assertEqual(choices, {"anchor": None, "retained": {"herald": 25, "dunedain": 50},
                                   "remove": {"knight": 784}, "available": {"herald": 25, "guardian": 80}})
        observed = {"ready": True, "native_outfit": True, "in_town": True, "commander": commander,
                    "formation_complete": True, "outfit_enabled": True, "capacity": 20, "formation_slots": 3,
                    "army": original, "stock": stock, "eligible": list(stock),
                    "selection": {"Guardian": 70}, "formation_draft": {"Guardian": 70, "Herald": 25, "Dúnedain": 50}}
        quote = proposal("refill", plan, observed, empty_totals())
        self.assertEqual(quote["stock_after"], {"guardian": 30, "knight": 834})
        self.assertEqual(quote["army_after"], {"guardian": 70, "herald": 25, "dunedain": 50})
        healthy = {**observed, "stock": {**stock, "Knight": 51}}
        self.assertIsNone(proposal("refill", plan, healthy, empty_totals()))
        exhausted = {"Knight": 50, "Herald": 0, "Dúnedain": 0, "Guardian": 20}
        no_alternate = formation_replacement_options(troops, original, exhausted, exhausted, 3)
        self.assertEqual(no_alternate["remove"], {})

    def test_fort_draft_preserves_stocked_slots_and_can_use_a_partial_native_fill(self):
        base = {"A": 10, "B": 20, "C": 30}
        costs = dict.fromkeys("ABCDE", 1)
        for stock, removed in (({"A": 2, "B": 3, "C": 0, "D": 7, "E": 0}, {"c"}),
                               ({"A": 2, "B": 0, "C": 0, "D": 7, "E": 6}, {"b", "c"})):
            with self.subTest(removed=removed):
                draft = fort_reinforcement_plan({"auto_fill": True}, 100, base, stock, costs, ["D", "E"], None, 3)
                self.assertEqual(set(draft["remove"]), removed)
                self.assertEqual(draft["anchor"], "a")
                self.assertEqual(draft["formation"]["a"], 10)
                self.assertEqual(draft["allocation"]["d"], 7)
        with self.assertRaisesRegex(ValueError, "required stock"):
            fort_reinforcement_plan({"manual": {"D": 30}}, 100, base, stock, costs, ["D", "E"], None, 3)

    def test_fort_replaces_only_the_stocked_slot_needed_for_an_explicitly_required_type(self):
        army = {"A": 65, "B": 20, "C": 15}
        stock = dict.fromkeys("ABCDE", 300)
        costs = dict.fromkeys("ABCDE", 1)
        policy = {"include": ["D"], "auto_fill": True}
        draft = fort_reinforcement_plan(policy, 100, army, stock, costs, ["D", "E"], None, 3)
        self.assertEqual(draft, {"anchor": "a", "remove": {"c": 15}, "allocation": {"d": 15},
                                 "formation": {"a": 65, "b": 20, "d": 15}})

        config = {"session_id": "test", "selection": {"include": ["Balin"]}, "troops": policy}
        observed = {"native_fort": True, "ready": True, "commander": "Balin", "fort": [100, 200],
                    "complete_roster": True, "reinforce_enabled": True, "capacity": 100, "formation_slots": 3,
                    "army": army, "stock": stock, "command_cost": {}, "eligible": ["D", "E"],
                    "selection": {"D": 14}, "retained_slot": "A", "formation_draft": {"A": 65, "B": 20, "D": 14}}
        plan = validate_plan(config)
        quote = proposal("refill", plan, observed, empty_totals())
        self.assertEqual(quote["removed_slots"], {"c": 15})
        self.assertEqual(quote["allocation"], {"d": 14})
        for bad in ({"formation_draft": {"A": 65, "D": 14}},
                    {"formation_slots": 4}, {"stock": {name: count for name, count in stock.items() if name != "C"}}):
            with self.subTest(bad=bad):
                self.assertIsNone(proposal("refill", plan, {**observed, **bad}, empty_totals()))
        automatic = validate_plan({**config, "troops": {"auto_fill": True}})
        self.assertIsNone(proposal("refill", automatic, observed, empty_totals()))

    def test_ratio_requires_exact_native_selection_and_exposes_final_mix(self):
        config = {**PLAN, "refill": {**PLAN["refill"], "max_units_per_session": 20},
                  "troops": {"ratios": {"Militia": 50, "Guardian": 50},
                             "commanders": {"Balin": {"ratio_basis": "headcount"}}}}
        plan = validate_plan(config)
        observed = {**REFILL, "army": {"Militia": 2},
                    "stock": {"Militia": 7, "Guardians": 10}, "eligible": ["Militia", "Guardian"],
                    "capacity": 5, "command_cost": {"Militia": 1, "Guardian": 2},
                    "selection": {"Militia": 1, "Guardians": 1}}
        preview = proposal("refill", plan, observed, empty_totals())
        self.assertEqual(preview["ratio"], {"basis": "headcount", "requested_percent": {"Militia": 50, "Guardian": 50},
                                            "final_units": {"militia": 3, "guardian": 1},
                                            "final_command": {"militia": 3, "guardian": 2}})
        self.assertIsNone(proposal("refill", plan, {**observed, "selection": {"Militia": 3}}, empty_totals()))
        self.assertIsNone(proposal("refill", plan, {**observed, "stock": {"Militia": 7}}, empty_totals()))

    def test_verified_wounds_wake_an_empty_apothecary_once_and_preserve_other_delays(self):
        flow = self.journal()
        revision = "revision-a"
        for reason in ("verified job active", "pending receipt", "no wounded troops displayed"):
            with self.subTest(reason=reason):
                schedule = flow.updated_schedule("test", revision, "heal", None, 280, reason)
                flow.save({**flow.data, "schedule": schedule})
                flow.note_wounds("test", revision, 0)
                self.assertEqual(flow.next_check("test", revision, "heal", None)["at"], 280)
                flow.note_wounds("test", revision, 48)
                check = flow.next_check("test", revision, "heal", None)
                expected = 100 if reason == "no wounded troops displayed" else 280
                self.assertEqual(check["at"], expected)
                with patch.object(flow, "save") as save:
                    flow.note_wounds("test", revision, 48)
                    save.assert_not_called()
        self.assertEqual(self.journal().next_check("test", revision, "heal", None)["at"], 100)

    def test_observer_refusal_does_not_leave_a_phantom_training_job(self):
        driver = FixtureDriver(self, "training", TRAINING, TRAINING_PROOF)
        with patch.object(driver, "submit", side_effect=ObserverUnavailable("queue full")):
            with self.assertRaises(ObserverUnavailable):
                self.journal().step("training", PLAN, "revision-a", driver, lambda: None, subject="upper_left")
        self.assertIsNone(self.journal().pending)
        self.assertEqual(driver.inputs, [])
        self.assertEqual(self.journal().totals("test")["trained"], {})

    def test_gold_levy_requires_an_exact_free_or_budgeted_paid_offer(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "max_claims_per_session": 1}})
        total = empty_totals()
        free = proposal("levy", plan, LEVY, total)
        self.assertEqual((free["mode"], free["gems_before"]), ("free", 40))
        self.assertIsNone(proposal("levy", plan, {**LEVY, "gems_owned": None}, total))
        self.assertIsNone(proposal("levy", plan, {**LEVY, "claims_remaining": 0}, total))
        self.assertIsNone(proposal("levy", plan, {**LEVY, "free_cost_gems": False}, total))
        self.assertIsNone(proposal("levy", plan, {**LEVY, "offer_id": None}, total))
        plan["levy"] = LEVY_POLICY
        self.assertEqual(proposal("levy", plan, LEVY, total)["mode"], "double")
        for changed in ({"double_cost_gems": None}, {"gems_owned": 39}, {"double_gold": 0}):
            with self.subTest(changed=changed):
                self.assertEqual(proposal("levy", plan, {**LEVY, **changed}, total)["mode"], "free")
        self.assertEqual(proposal("levy", plan, {**LEVY, "double_gold": 2501}, total)["gold"], 2501)
        self.assertIsNone(proposal("levy", plan, LEVY, {**total, "levy_claims": 1}))
        self.assertEqual(proposal("levy", plan, LEVY, {**total, "levy_gems": 1})["mode"], "free")
        free_plan = validate_plan({**PLAN, "levy": {"enabled": True}})
        self.assertEqual(proposal("levy", free_plan, LEVY, total)["mode"], "free")
        unbounded = validate_plan({**PLAN, "levy": {"enabled": True, "double_with_gems": True,
                                                  "max_claims_per_session": None}})
        quoted = {**LEVY, "double_gold": 2501}
        self.assertEqual(proposal("levy", unbounded, quoted, {**total, "levy_claims": 4})["gold"], 2501)
        self.assertEqual(proposal("levy", unbounded, {**quoted, "gems_owned": 9}, total)["mode"], "free")

    def test_gold_levy_follows_verified_sequence_after_each_restart_then_requires_double(self):
        sequence = ["double", "free", "double", "free", "double"]
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "double_with_gems": True,
                                              "claim_sequence": sequence, "require_double": True}})
        modes = [*sequence, "double", "double"]
        gems = 100
        for index, mode in enumerate(modes):
            with self.subTest(index=index, mode=mode):
                journal = self.journal()
                totals = journal.totals("test")
                self.assertEqual(totals["levy_claims"], index)
                offer = {**LEVY, "gems_owned": gems, "offer_id": f"offer-{index}", "double_gold": 2499}
                if mode == "double":
                    denied = {**offer, "gems_owned": 9}
                    self.assertIsNone(proposal("levy", plan, denied, totals))
                gold, cost = (2499, 10) if mode == "double" else (1250, 0)
                retry_at = self.clock + 240
                receipt = {
                    "levy_receipt": {"id": f"claim-{index}", "offer_id": offer["offer_id"],
                                     "gold": gold, "gem_cost": cost},
                    "claims_remaining": 3, "gems_owned": gems - cost, "next_available_at": retry_at,
                }
                driver = FixtureDriver(self, "levy", offer, receipt)
                self.assertEqual(journal.step("levy", plan, "revision", driver, lambda: None),
                                 "maintenance verified")
                self.assertEqual(driver.inputs, ["levy"])
                self.assertEqual(self.journal().data["receipts"][-1]["mode"], mode)
                self.assertEqual(self.journal().next_check("test", "revision", "levy", None)["at"], retry_at)
                self.clock = retry_at
                gems -= cost
        self.assertEqual(self.journal().totals("test")["levy_gems"], 50)

    def test_levy_sequence_rejects_unknown_modes_or_unapproved_doubling(self):
        for policy in ({"claim_sequence": "free"}, {"claim_sequence": ["paid"]},
                       {"claim_sequence": ["double"]}, {"require_double": True}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                validate_plan({**PLAN, "levy": {"enabled": True, **policy}})

    def test_gold_levy_entry_requires_free_authorization_and_reserves_against_repeat(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "claim_sequence": ["free", "double"],
                                                "require_double": True, "double_with_gems": True}})
        double = {**plan, "levy": {**plan["levy"], "claim_sequence": ["double"]}}
        flow = self.journal()
        proof = {"claims_remaining": 5, "gems_owned": 40, "gold_display": "112.3k", "observed_at": flow.now()}
        inputs = []

        def tap():
            self.assertEqual(self.journal().unresolved_for("levy", None)["mode"], "entry")
            inputs.append("entry")

        self.assertFalse(flow.open_levy_entry_once(double, "rev", proof, lambda: None, tap))
        self.assertTrue(flow.open_levy_entry_once(plan, "rev", proof, lambda: None, tap))
        self.assertFalse(self.journal().open_levy_entry_once(plan, "rev", proof, lambda: None, tap))
        self.assertEqual(inputs, ["entry"])
        self.assertEqual(self.journal().totals(plan["session_id"])["levy_claims"], 0)

    def test_native_levy_uses_accepted_gold_and_exact_gems_with_a_rounded_wallet(self):
        plan = validate_plan({**PLAN, "levy": LEVY_POLICY})
        before = {**LEVY, "native_offer": True, "verified_ui": True,
                  "gold_display": "121.7k", "gold_owned": None}
        receipt = {"id": "native", "offer_id": LEVY["offer_id"], "gold": 2501,
                   "gem_cost": 10, "mode": "double", "native_success": True}
        after = {"levy_receipt": receipt, "gold_display": "124.2k", "gold_owned": None,
                 "gems_owned": 30, "claims_remaining": 3, "next_available_at": self.clock + 240}
        driver = FixtureDriver(self, "levy", before, {**after, "gems_owned": 29})
        flow = self.journal()
        self.assertIn("no exact receipt", flow.step("levy", plan, "revision", driver, lambda: None))
        driver.frame = after
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        proof = self.journal().data["receipts"][-1]["proof"]
        self.assertEqual((proof["gold"], proof["gems_spent"]), (2501, 10))
        self.assertFalse(proof["gold_wallet_delta_verified"])
        self.assertEqual(driver.inputs, ["levy"])

    def test_levy_entry_was_nonmutating_only_when_its_native_panel_matches(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True}})
        flow = self.journal()
        before = {"claims_remaining": 5, "gems_owned": 40, "gold_display": "121.7k",
                  "observed_at": self.clock}
        self.assertTrue(flow.open_levy_entry_once(plan, "entry", before, lambda: None, lambda: None))
        panel = {**before, "native_offer": True}
        self.assertFalse(flow.confirm_levy_entry({**panel, "claims_remaining": 4}))
        self.assertFalse(flow.confirm_levy_entry({**panel, "gems_owned": 39}))
        self.assertTrue(flow.confirm_levy_entry(panel))
        self.assertIsNone(self.journal().unresolved_for("levy", None))
        self.assertEqual(self.journal().totals("test")["levy_claims"], 0)

    def test_gold_levy_reconciles_exactly_after_restart_without_retrying_the_claim(self):
        plan = validate_plan({**PLAN, "levy": LEVY_POLICY})
        receipt = {"levy_receipt": {"id": "claim-1", "offer_id": LEVY["offer_id"], "gold": 2500, "gem_cost": 10},
                   "claims_remaining": 3, "gems_owned": 30, "next_available_at": self.clock + 240}
        driver = FixtureDriver(self, "levy", LEVY, {**receipt, "gems_owned": 31})
        flow = self.journal()
        reason = flow.step("levy", plan, "revision-levy", driver, lambda: None)
        self.assertIn("no exact receipt", reason)
        self.assertEqual(flow.pending["gem_cost"], 10)
        self.assertEqual(flow.totals("test")["levy_claims"], 0)
        driver.frame = {**receipt, "claims_remaining": 2}
        flow = self.journal()
        self.assertIn("no exact receipt", flow.reconcile(driver))
        driver.frame = receipt
        self.assertEqual(flow.reconcile(driver), "maintenance verified")
        self.assertEqual(driver.inputs, ["levy"])
        self.assertEqual(flow.totals("test")["levy_gold"], 2500)
        self.assertEqual(flow.totals("test")["levy_gems"], 10)
        self.assertEqual(flow.next_check("test", "revision-levy", "levy", None)["at"], self.clock + 240)
        driver.observations.clear()
        self.assertEqual(flow.step("levy", plan, "revision-levy", driver, lambda: None),
                         "Gold Levy session claim limit reached")
        self.assertEqual(driver.observations, [])

    def test_gold_levy_ui_requires_exact_gold_balance_before_and_after_claim(self):
        plan = validate_plan({**PLAN, "levy": LEVY_POLICY})
        frame = {**LEVY, "verified_ui": True, "gold_owned": 9000}
        self.assertIsNone(proposal("levy", plan, {**frame, "gold_owned": "9.0k"}, empty_totals()))
        receipt = {"levy_receipt": {"id": "claim-checked", "offer_id": LEVY["offer_id"], "gold": 2500,
                                    "gem_cost": 10}, "claims_remaining": 3, "gems_owned": 30}
        driver = FixtureDriver(self, "levy", frame, {**receipt, "gold_owned": 11501})
        self.assertIn("no exact receipt", self.journal().step("levy", plan, "rev", driver, lambda: None))
        self.assertEqual(self.journal().pending["gold_before"], 9000)
        self.assertEqual(self.journal().totals("test")["levy_gold"], 0)
        driver.frame = {**receipt, "gold_owned": 11500}
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        self.assertEqual(driver.inputs, ["levy"])
        self.assertEqual(self.journal().totals("test")["levy_gold"], 2500)

    def test_free_gold_levy_holds_the_receipt_until_gems_are_verifiably_unchanged(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "max_claims_per_session": 1}})
        frame = {**LEVY, "verified_ui": True, "gold_owned": 9000}
        self.assertIsNone(proposal("levy", plan, {**frame, "gems_owned": None}, empty_totals()))
        receipt = {"levy_receipt": {"id": "free-1", "offer_id": LEVY["offer_id"], "gold": 1250, "gem_cost": 0},
                   "claims_remaining": 3, "gold_owned": 10250}
        driver = FixtureDriver(self, "levy", frame, {**receipt, "gems_owned": 30})
        self.assertIn("no exact receipt", self.journal().step("levy", plan, "rev", driver, lambda: None))
        self.assertEqual(self.journal().pending["gems_before"], 40)
        driver.frame = receipt
        self.assertIn("no exact receipt", self.journal().reconcile(driver))
        driver.frame = {**receipt, "gems_owned": 40}
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        self.assertEqual(driver.inputs, ["levy"])

    def test_older_free_levy_without_gem_baseline_stays_pending(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "max_claims_per_session": 1}})
        receipt = {"levy_receipt": {"id": "free-legacy", "offer_id": LEVY["offer_id"], "gold": 1250, "gem_cost": 0},
                   "claims_remaining": 3, "gems_owned": 40}
        driver = FixtureDriver(self, "levy", LEVY, {**receipt, "gems_owned": 39})
        flow = self.journal()
        self.assertIn("no exact receipt", flow.step("levy", plan, "rev", driver, lambda: None))
        flow.save({**flow.data, "pending": {**flow.pending, "gems_before": None}})
        driver.frame = receipt
        self.assertIn("no exact receipt", self.journal().reconcile(driver))
        self.assertEqual(driver.inputs, ["levy"])
        self.assertEqual(self.journal().totals("test")["levy_claims"], 0)

    def test_unavailable_levy_schedules_verified_reset_without_input(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True, "max_claims_per_session": 2}})
        reset = self.clock + 3600
        driver = FixtureDriver(self, "levy", {"next_available_at": reset, "reason": "all levies claimed"}, None)
        flow = self.journal()
        self.assertEqual(flow.step("levy", plan, "rev", driver, lambda: None), "all levies claimed")
        self.assertEqual(flow.next_check("test", "rev", "levy", None)["at"], reset)
        self.assertEqual(driver.inputs, [])

    def test_verified_native_deadline_survives_unrelated_plan_change_in_the_same_session(self):
        plan = validate_plan({**PLAN, "levy": {"enabled": True}})
        reset = self.clock + 3600
        driver = FixtureDriver(self, "levy", {"next_available_at": reset, "reason": "all levies claimed"}, None)
        flow = self.journal()
        flow.step("levy", plan, "prior", driver, lambda: None)
        ordinary = flow.updated_schedule("test", "prior", "refill", "balin", self.clock + 30, "army composition verified")
        flow.save({**flow.data, "schedule": ordinary})
        restarted = self.journal()
        self.assertEqual(restarted.next_check("test", "current", "levy", None)["at"], reset)
        self.assertFalse(restarted.next_check("test", "current", "refill", "balin"))
        self.assertFalse(restarted.next_check("different-session", "current", "levy", None))

    def test_disabled_levy_never_opens_the_panel(self):
        driver = FixtureDriver(self, "levy", LEVY, None)
        self.assertEqual(self.step("levy", driver), "Gold Levy disabled")
        self.assertEqual(driver.observations, [])

    def test_legacy_journal_defaults_levy_counts_and_rejects_partial_counts(self):
        totals = {key: value for key, value in empty_totals().items() if not key.startswith("levy_")}
        data = {"pending": None, "receipts": [], "sessions": {"test": {"binding": BINDING, "totals": totals}}}
        atomic_json(self.path, data)
        self.assertEqual(self.journal().totals("test"), empty_totals())
        totals["levy_claims"] = 1
        atomic_json(self.path, data)
        with self.assertRaisesRegex(ValueError, "Invalid maintenance journal"):
            self.journal()

    def test_recall_speedup_requires_return_route_item_budget_and_matched_receipt(self):
        from control import validate_plan
        from maintenance_flow import confirmation, empty_totals, proposal

        config = {"enabled": True, "min_remaining_seconds": 60, "max_item_seconds": 60,
                  "priorities": ["Return 5m", "Return 1m"], "keep_items": 3, "max_items_per_session": 1}
        plan = {**PLAN, "selection": {"include": ["Isildur"]}, "recall_speedups": config}
        validate_plan(plan)
        job = {"id": "return", "job_id": "return-2", "state": "returning",
               "destination": [500, 600], "remaining_seconds": 100}
        items = {"Return 5m": {"seconds": 300, "count": 9}, "Return 1m": {"seconds": 60, "count": 4}}
        seen = {"ready": True, "job": job, "commander": "Isildur", "item_seconds": 60, "item": "Return 1m",
                "eligible_items": items, "uses_owned_item": True, "gem_cost": 0, "owned_speedups": 4,
                "observed_at": 1000}
        totals = empty_totals()
        intent = proposal("recall_speedup", plan, seen, totals, subject="isildur")
        self.assertEqual(intent["item"], "Return 1m")
        for quote in ({}, {"gem_cost": 1}, {"gem_cost": False}):
            unverified = {key: value for key, value in seen.items() if key != "gem_cost"}
            self.assertIsNone(proposal("recall_speedup", plan, {**unverified, **quote}, totals, subject="isildur"))
        self.assertIsNone(proposal("recall_speedup", plan, {**seen, "job": {**job, "state": "outbound"}}, totals))
        self.assertIsNone(proposal("recall_speedup", plan, {**seen, "owned_speedups": 3}, totals))
        self.assertIsNone(proposal("recall_speedup", plan, seen, {**totals, "recall_speedups": 1}))
        plan["recall_speedups"] = {**config, "commanders": {"Isildur": {"keep_items": 4}}}
        self.assertIsNone(proposal("recall_speedup", plan, seen, totals))
        proof = {"observed_at": 1003, "job": {**job, "remaining_seconds": 37},
                 "owned_speedups": 3, "commander": "Isildur",
                 "applied": {"id": "apply-1", "job_id": "return-2", "item": "Return 1m", "seconds": 60}}
        intent.update(kind="recall_speedup", at=1000)
        self.assertEqual(confirmation(intent, proof), {"application_id": "apply-1", "remaining_seconds": 37})
        native_timer = {**proof, "job": {**proof["job"], "remaining_seconds": 52}}
        self.assertEqual(confirmation(intent, native_timer), {"application_id": "apply-1", "remaining_seconds": 52})
        self.assertIsNone(confirmation(intent, {**proof, "job": {**proof["job"], "state": "outbound"}}))
        self.assertIsNone(confirmation(intent, {**proof, "job": {**proof["job"], "remaining_seconds": 98}}))
        self.assertIsNone(confirmation(intent, {**proof, "job": {**proof["job"], "destination": [5, 6]}}))
        self.assertIsNone(confirmation(intent, {**proof, "owned_speedups": 4}))
        notice = {**proof, "job": {**job, "remaining_seconds": None},
                  "native_item_notice": "Return 1m", "owned_speedups": None}
        self.assertEqual(confirmation(intent, notice), {
            "application_id": "apply-1", "remaining_seconds": None,
            "source": "native item-use notice", "inventory_delta_verified": False,
        })
        self.assertIsNone(confirmation(intent, {**notice, "native_item_notice": "Return 5m"}))
        self.assertIsNone(confirmation(intent, {**notice, "observed_at": 1008}))
        plan["recall_speedups"] = config
        scope = {"named": set(), "verified_auto": set(), "reserved": [],
                 "return_routes": {"isildur": {"origin": [120, 340], "destination": job["destination"]}}}
        bounded = {**seen, "job": {**job, "origin": [120, 340]}}
        self.assertIsNone(proposal("recall_speedup", plan, seen, totals, subject="isildur", roster=scope))
        details = proposal("recall_speedup", plan, bounded, totals, subject="isildur", roster=scope)
        self.assertEqual(details["origin"], [120, 340])
        scoped_intent = {**intent, **details}
        self.assertIsNone(confirmation(scoped_intent, proof))
        self.assertIsNotNone(confirmation(scoped_intent, {**proof, "job": {**proof["job"], "origin": [120, 340]}}))
        self.clock = 1000
        driver = FixtureDriver(self, "recall_speedup", seen, proof)
        submit = driver.submit

        def submit_then_wait(kind, intent):
            submit(kind, intent)
            self.clock = 1003

        driver.submit = submit_then_wait
        flow = self.journal()
        self.assertEqual(flow.step("recall_speedup", plan, "revision-a", driver, lambda: None,
                                   subject="isildur"), "maintenance verified")
        receipt = flow.data["receipts"][0]
        pending = {key: value for key, value in receipt.items() if key not in {"proof", "verified_at"}}
        flow.save({**flow.data, "pending": pending})
        driver.frame = {**proof, "observed_at": 1005, "job": {**proof["job"], "remaining_seconds": 35}}
        self.clock = 1005
        self.assertEqual(self.journal().reconcile(driver), "pending maintenance receipt was already recorded")
        self.assertEqual(self.journal().totals("test")["recall_speedups"], 1)
        self.assertEqual(driver.inputs, ["recall_speedup"])
        validate_plan({**PLAN, "recall_speedups": {"enabled": True}})
        with self.assertRaises(ValueError):
            validate_plan({**PLAN, "session_id": None, "recall_speedups": {"enabled": True}})

    def test_instant_recall_uses_owned_items_first_and_checks_gems_independently(self):
        from maintenance_flow import confirmation, empty_totals, proposal

        plan = {**PLAN, "selection": {"include": ["Isildur"]},
                "recall_speedups": {"enabled": True, "instant": True, "gems_enabled": True,
                                    "max_items_per_session": None, "max_gems_per_session": None}}
        validate_plan(plan)
        job = {"id": "return", "job_id": "return-2", "state": "returning", "remaining_seconds": 12,
               "origin": [120, 340], "destination": [500, 600]}
        quote = {"ready": True, "job": job, "commander": "Isildur", "observed_at": 1000,
                 "inventory_complete": True, "eligible_items": {"Return 1m": {"count": 2, "seconds": 60}},
                 "uses_owned_item": False, "instant_return": True, "gems_owned": 40, "gem_cost": 7}
        totals = {**empty_totals(), "recall_speedups": 1000, "recall_gems": 90}
        self.assertIsNone(proposal("recall_speedup", plan, quote, totals))
        owned = {**quote, "uses_owned_item": True, "gem_cost": 0,
                 "item": "Return 1m", "owned_speedups": 2, "item_seconds": 60}
        self.assertEqual(proposal("recall_speedup", plan, owned, totals)["item"], "Return 1m")
        partial = {**quote, "inventory_complete": False, "eligible_items": {}}
        self.assertIsNone(proposal("recall_speedup", plan, partial, totals))
        plan["recall_speedups"]["priorities"] = ["Return 1m"]
        observed_empty = {**partial, "eligible_items": {"Return 1m": {"count": 0, "seconds": 60}}}
        self.assertEqual(proposal("recall_speedup", plan, observed_empty, totals)["gem_cost"], 7)
        self.assertIsNone(proposal("recall_speedup", plan, partial, totals))
        del plan["recall_speedups"]["priorities"]
        plan["recall_speedups"]["max_items_per_session"] = 1000
        self.assertIsNone(proposal("recall_speedup", plan, owned, totals))
        plan["recall_speedups"]["max_gems_per_session"] = 96
        self.assertIsNone(proposal("recall_speedup", plan, quote, totals))
        plan["recall_speedups"]["max_gems_per_session"] = None
        self.assertEqual(proposal("recall_speedup", plan, partial, totals)["gem_cost"], 7)
        for override in ({"gems_owned": None}, {"gems_owned": 6}, {"gem_cost": 0}, {"gem_cost": None}):
            self.assertIsNone(proposal("recall_speedup", plan, {**quote, **override}, totals))
        intent = {**proposal("recall_speedup", plan, quote, totals), "kind": "recall_speedup", "at": 1000}
        proof = {**quote, "gems_owned": 33, "observed_at": 1001,
                 "job": {**job, "state": "arrived", "remaining_seconds": 0},
                 "applied": {"id": "instant-return-2", "job_id": job["job_id"], "payment": "gems", "gem_cost": 7}}
        self.assertEqual(confirmation(intent, proof), {"application_id": "instant-return-2",
                                                      "remaining_seconds": 0, "gems_spent": 7})
        self.assertIsNone(confirmation(intent, {**proof, "gems_owned": 32}))
        self.assertIsNone(confirmation(intent, {**proof, "job": {**proof["job"], "destination": [500, 601]}}))
        plan["recall_speedups"]["gems_enabled"] = False
        self.assertIsNone(proposal("recall_speedup", plan, quote, totals))

    def test_each_action_records_exact_proof_and_preserves_budgets_after_restart(self):
        cases = [("training", TRAINING, TRAINING_PROOF), ("refill", REFILL, REFILL_PROOF),
                 ("heal", HEAL, HEAL_PROOF), ("owned_speedup", SPEEDUP, SPEEDUP_PROOF)]
        for kind, before, after in cases:
            with self.subTest(kind=kind):
                driver = FixtureDriver(self, kind, before, after)
                self.assertEqual(self.step(kind, driver), "maintenance verified")
                self.assertEqual(driver.inputs, [kind])
                self.assertIsNone(self.journal().pending)
                driver.frame = before
                if kind != "heal":
                    self.assertIn("outside plan limits", self.step(kind, driver))
                    self.assertEqual(driver.inputs, [kind])
        self.assertEqual(self.journal().totals("test"), {"refill_units": 3, "heal_units": 2,
                         "heal_jobs_unknown_headcount": 0, "speedups": 1, "recall_speedups": 0,
                         "levy_claims": 0, "levy_gold": 0, "levy_gems": 0, "recall_gems": 0,
                         "trained": {"Militia": 4}, "training_spend": {"grain": 12}, "heal_spend": {"grain": 8}})

    def test_unknown_preview_malformed_budget_or_wrong_selection_never_submits(self):
        for kind, preview in [
            ("refill", {**REFILL, "complete_roster": False}), ("refill", {**REFILL, "commander": "Bilbo"}),
            ("refill", {**REFILL, "commander": "Gandalf"}), ("refill", {**REFILL, "in_town": False}),
            ("refill", {**REFILL, "selection": {"militia": 4}}), ("training", None),
            ("training", {**TRAINING, "job": {"state": "free"}}), ("training", {**TRAINING, "observed_at": 3}),
            ("training", {**TRAINING, "minimum_batches": {"Militia": 50}}),
            ("training", {**TRAINING, "minimum_batches": {"Militia": 0}}),
            ("training", {**TRAINING, "minimum_batches": {"Other": 4}}),
            ("training", {**TRAINING, "resources": {"grain": "2.0m"}}), ("heal", {**HEAL, "used": 189.999}),
            ("heal", {**HEAL, "resources": {"grain": 47}}), ("owned_speedup", {**SPEEDUP, "uses_owned_item": False}),
        ]:
            with self.subTest(kind=kind, preview=preview):
                driver = FixtureDriver(self, kind, preview, None)
                self.assertIn("outside plan limits", self.step(kind, driver))
                self.assertEqual(driver.inputs, [])
                self.assertIsNone(self.journal().pending)
                self.assertFalse(self.journal().data["receipts"])

    def test_lost_response_and_wrong_job_block_retries_until_exact_proof(self):
        driver = FixtureDriver(self, "training", TRAINING, None)
        driver.failure = TimeoutError("response was lost")
        with self.assertRaises(TimeoutError):
            self.step("training", driver)
        for bad_proof in (None, TRAINING, {"job": {**TRAINING_PROOF["job"], "job_id": "prior"}},
                          {"job": {**TRAINING_PROOF["job"], "quantity": 3}},
                          {"job": {**TRAINING_PROOF["job"], "spend": {"grain": 11}}}):
            driver.frame = bad_proof
            self.assertIn("no exact receipt", self.step("training", driver))
            self.assertIsNotNone(self.journal().pending)
        driver.frame = TRAINING_PROOF
        self.assertIn("qualified adapter and emulator", self.journal(["other", "game", 0]).reconcile(driver))
        self.assertEqual(self.journal().reconcile(driver), "maintenance verified")
        self.assertEqual(self.journal().reconcile(driver), "idle")
        self.assertEqual(driver.inputs, ["training"])

    def test_refill_requires_exact_saved_army_and_stock_deltas(self):
        driver = FixtureDriver(self, "refill", REFILL, {**REFILL_PROOF, "stock": {"militia": 3}})
        self.assertIn("no exact receipt", self.step("refill", driver))
        self.assertEqual(self.journal().totals("test")["refill_units"], 0)
        self.assertEqual(driver.inputs, ["refill"])

    def test_refill_verifies_an_already_compliant_army_without_submitting(self):
        driver = FixtureDriver(self, "refill", {**REFILL, "army": {"militia": 5}, "selection": {}}, None)
        self.assertEqual(self.step("refill", driver), "army composition verified")
        flow = self.journal()
        self.assertEqual(flow.next_check("test", "revision-a", "refill", "balin")["reason"],
                         "army composition verified")
        self.assertEqual(flow.next_check("test", "revision-b", "refill", "balin"), {})
        self.assertEqual(flow.data["receipts"], [])
        self.assertEqual(driver.inputs, [])

    def test_speedup_does_not_infer_completion_from_the_timer_or_inventory(self):
        driver = FixtureDriver(self, "owned_speedup", SPEEDUP, {"job": HEAL_PROOF["job"], "owned_speedups": 2})
        self.assertIn("no exact receipt", self.step("owned_speedup", driver))
        self.assertEqual(self.journal().totals("test")["speedups"], 0)

    def test_changed_plan_between_persistence_and_submit_blocks_input(self):
        driver = FixtureDriver(self, "training", TRAINING, TRAINING_PROOF)

        def pause_after_intent():
            if self.path.exists():
                raise ControlChanged("plan changed")

        with self.assertRaises(ControlChanged):
            self.step("training", driver, pause_after_intent)
        self.assertIsNone(self.journal().pending)
        self.assertEqual(driver.inputs, [])

    def test_failed_intent_write_blocks_input(self):
        driver = FixtureDriver(self, "training", TRAINING, TRAINING_PROOF)
        with patch("maintenance_flow.atomic_json", side_effect=OSError("drive full")), self.assertRaises(OSError):
            self.step("training", driver)
        self.assertEqual(driver.inputs, [])

    def test_invalid_budget_journal_blocks_restart(self):
        atomic_json(self.path, {"pending": None, "receipts": [], "sessions": {"test": {"binding": BINDING,
                    "totals": {"speedups": -1}}}})
        with self.assertRaisesRegex(ValueError, "Invalid maintenance journal"):
            self.journal()
