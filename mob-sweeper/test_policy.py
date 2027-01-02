from itertools import product
import unittest

from control import validate_plan
from maintenance import (allocate_troops, apothecary_due, choose_healing, choose_training, due_training_slot,
                         reconcile_training, troop_override, troop_policy)
from policy import (OBSERVATION_VERSION, available_commands, comparable_reports, encounter_allowed, global_mob_levels,
                    historical_gate, metrics,
                    occupied, outbound_marches, record_metrics, reward_rates, reward_totals, roster_status,
                    supported_win_floor, target_score)


SAFETY = {"allowed_difficulties": ["Evenly matched"], "min_verified_battles": 4, "min_supported_win_percent": 55,
          "max_losses_per_battle": 50, "max_session_losses": 90}
MOB = (40, (5, 6), "Marshal")
ROW = {"name": "A", "level": 43, "power": 70940}
BATTLE = {"commander": "A", "commander_level": 43, "mob": "Marshal", "defender_power": 51810, "power": 70940,
          "level": 40, "observation_version": OBSERVATION_VERSION, "result": "victory",
          "rewards": {"gems": 72, "mathom_coins": 1, "commander_xp": 4000}, "resource_costs": {"wood": 4},
          "losses": 20, "cost": 20, "attempted_at": 100, "reported_at": 180}


class CommanderPolicyTests(unittest.TestCase):
    def test_expired_marches_do_not_inflate_outbound_status_or_lose_the_reservation(self):
        outbound = {"commander": "A", "eta_at": 15}
        expired = {"commander": "B", "eta_at": 10}
        finished = {"commander": "C", "eta_at": 18, "report_checked_at": 10}
        records = [outbound, expired, finished]
        self.assertEqual(outbound_marches(records, 10), [outbound])
        self.assertTrue(occupied(records, commander="B"))

    def test_explicit_unlimited_commander_caps_do_not_enable_duplicates_or_pending_actions(self):
        limits = {"max_concurrent": None, "max_total_commanders": None, "auto_fill": True, "exclude": ["B"]}
        plan = validate_plan({"session_id": "fixture", "selection": limits, "safety": SAFETY})
        deployed = [{"commander": f"unit {index}", "coordinates": [5, index]} for index in range(50)]
        self.assertGreater(available_commands(limits["max_concurrent"], deployed, None), 0)
        self.assertEqual(available_commands(limits["max_concurrent"], deployed, {"commander": "A"}), 0)
        self.assertTrue(occupied(deployed, "Unit 22"))
        self.assertEqual(roster_status(plan, [f"unit {index}" for index in range(50)], "A"), "")
        self.assertEqual(roster_status(plan, [], "B"), "commander excluded")

    def test_manual_automatic_and_hybrid_rosters(self):
        for selection, roster, expected in [
            ({"include": ["A", "B"], "exclude": ["C"], "max_total_commanders": 5}, [], {"A", "B"}),
            ({"include": [], "exclude": ["C"], "auto_fill": True, "max_total_commanders": 5}, [], {"A", "B", "D", "E", "F", "G"}),
            ({"include": ["A", "B"], "exclude": ["C"], "auto_fill": True, "max_total_commanders": 5},
             ["d", "e", "f"], {"A", "B", "D", "E", "F"}),
            ({"include": ["A", "B"], "exclude": ["C"], "auto_fill": True, "max_total_commanders": 5},
             ["d", "e", "f", "b"], {"A", "B", "D", "E", "F"}),
        ]:
            with self.subTest(selection=selection, roster=roster):
                plan = validate_plan({"session_id": "fixture", "selection": selection, "safety": SAFETY})
                actual = {name for name in "ABCDEFG" if not roster_status(plan, roster, name)}
                self.assertEqual(actual, expected)

    def test_rejects_overlap_excess_includes_and_missing_auto_evidence(self):
        for plan in [
            {"selection": {"include": ["Balín"], "exclude": ["Balin"]}},
            {"selection": {"include": ["A", "B"], "max_total_commanders": 1}},
            {"selection": {"max_total_commanders": 5, "auto_fill": True}},
            {"safety": {"allowed_difficulties": ["made up difficulty"]}},
        ]:
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                validate_plan({"session_id": "fixture", **plan})

    def test_legacy_roster_can_exclude_a_listed_commander(self):
        plan = validate_plan({"sweep": [{"commander": "A"}], "selection": {"exclude": ["A"]}})
        self.assertEqual(roster_status(plan, [], "A"), "commander excluded")

    def test_named_difficulties_inherit_or_override_without_bypassing_exclusions(self):
        plan = validate_plan({
            "sweep": [
                {"commander": "Balín", "allowed_difficulties": []},
                {"commander": "Dáin", "allowed_difficulties": ["Evenly matched"]},
                {"commander": "Isildur"},
            ],
            "selection": {"exclude": ["Dain"]},
            "safety": {"allowed_difficulties": ["Evenly matched"]},
        })
        self.assertFalse(encounter_allowed(plan, "balin", "evenly matched"))
        self.assertTrue(encounter_allowed(plan, "Dain", "evenly matched"))
        self.assertTrue(encounter_allowed(plan, "Isildur", "evenly matched"))
        self.assertTrue(encounter_allowed(validate_plan({}), "Isildur", "evenly matched"))
        self.assertFalse(encounter_allowed(plan, "Isildur", None))
        self.assertEqual(roster_status(plan, [], "Dain"), "commander excluded")

    def test_rejects_invalid_or_ambiguous_named_difficulties(self):
        for invalid in (None, "Evenly matched", ["Unverified"], [1]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_plan({"sweep": [{"commander": "Balin", "allowed_difficulties": invalid}]})
        with self.assertRaisesRegex(ValueError, "Ambiguous difficulty override"):
            validate_plan({"selection": {"include": ["Balin"]},
                           "sweep": [{"commander": "Balín", "allowed_difficulties": []}, {"commander": "Balin"}]})
        with self.assertRaises(ValueError):
            validate_plan({"safety": {"allowed_difficulties": []}})

    def test_native_difficulty_threshold_and_commander_override(self):
        plan = validate_plan({
            "safety": {"difficulty_mode": "Overwhelming or easier"},
            "sweep": [{"commander": "Balin", "difficulty_mode": "Unrestricted"},
                      {"commander": "Isildur", "difficulty_mode": "Evenly matched or easier"},
                      {"commander": "Dain", "difficulty_mode": "Terrifying or easier"}],
        })
        labels = ("evenly matched", "overwhelming", "terrifying", None)
        for name, expected in {"Gandalf": (True, True, False, False), "Balin": (True,) * 4,
                               "Isildur": (True, False, False, False),
                               "Dain": (True, True, True, False)}.items():
            with self.subTest(commander=name):
                self.assertEqual(tuple(encounter_allowed(plan, name, label) for label in labels), expected)
        self.assertFalse(encounter_allowed(validate_plan({}), "Dain", "terrifying"))
        with self.assertRaisesRegex(ValueError, "Invalid difficulty mode"):
            validate_plan({"sweep": [{"commander": "Dain", "difficulty_mode": "Unverified label"}]})

    def test_native_level_range_can_be_used_independently_and_inherited_by_either_bound(self):
        settings = {"min_mob_level": 40, "max_mob_level": 45}
        plan = validate_plan({"safety": settings, "sweep": [{"commander": "Dain", "min_level": 45}]})
        self.assertEqual(global_mob_levels(plan), {"min_level": 40, "max_level": 45})
        with self.assertRaisesRegex(ValueError, "Invalid mob level range"):
            validate_plan({"safety": settings, "sweep": [{"commander": "Dain", "max_level": 39}]})

    def test_ambiguous_march_does_not_release_capacity(self):
        active = [{**BATTLE, "coordinates": [5, 6]}]
        self.assertEqual(available_commands(2, active, {}), 0)
        self.assertEqual(available_commands(2, active, None), 1)
        self.assertTrue(occupied(active, "a", (2, 3)))
        self.assertTrue(occupied(active, "B", (5, 6)))
        self.assertFalse(occupied(active, "B", (2, 3)))

    def test_calibration_requires_comparable_versioned_reports_and_keeps_unknown_unknown(self):
        records = [BATTLE] * 4 + [{**BATTLE, "observation_version": 0}, {**BATTLE, "power": 60000}]
        matched = comparable_reports(records, ROW, MOB, 51810)
        self.assertEqual(len(matched), 4)
        self.assertLess(supported_win_floor(4, 4), 1)
        self.assertEqual(historical_gate(SAFETY, matched, MOB, 51810, 53), "")
        self.assertIn("session loss", historical_gate(SAFETY, matched, MOB, 51810, 49))
        self.assertIn("insufficient", historical_gate(SAFETY, matched[:2], MOB, 51810, 53))
        self.assertIn("win history", historical_gate(SAFETY, matched[:2] + [{**BATTLE, "result": "defeat"}] * 2, MOB, 51810, 53))
        self.assertIn("unavailable", historical_gate(SAFETY, matched[:3] + [{**BATTLE, "losses": None}], MOB, 51810, 53))
        self.assertIn("exceed", historical_gate(SAFETY, matched[:3] + [{**BATTLE, "losses": 80}], MOB, 51810, 60))
        self.assertEqual(comparable_reports([{**BATTLE, "observation_version": 1}], ROW, MOB, 51810)[0]["losses"], 20)

    def test_scoring_uses_weighted_verified_net_and_real_effort(self):
        weights = {"reward_weights": {"gems": 4, "mathom_coins": 8, "commander_xp": 1},
                   "resource_cost_weights": {"wood": 3}, "loss_weight": 5, "min_verified_battles": 2}
        score = target_score(weights, [BATTLE, BATTLE], 20, 120)
        self.assertAlmostEqual(score, (72 * 4 + 8 + 4000 - 4 * 3 - 20 * 5) / 22)
        self.assertIsNone(target_score(weights, [BATTLE, {**BATTLE, "rewards": {"gems": 72}}], 20, 120))
        self.assertIsNone(target_score(weights, [BATTLE, {**BATTLE, "resource_costs": {}}], 20, 120))

    def test_metrics_keep_zero_and_unreadable_separate(self):
        totals = metrics()
        record_metrics(totals, BATTLE)
        record_metrics(totals, {**BATTLE, "result": "draw", "rewards": {"gems": 0}, "losses": None})
        self.assertEqual(totals["outcomes"], {"victory": 1, "defeat": 0, "draw": 1})
        self.assertEqual(totals["rewards"]["gems"], {"known_total": 72, "verified_receipts": 2, "unreadable_receipts": 0})
        self.assertEqual(totals["rewards"]["mathom_coins"]["unreadable_receipts"], 1)
        self.assertEqual(totals["commanders"]["a"]["commander_xp"]["known_total"], 4000)
        self.assertEqual(reward_rates(totals, 3700)["gems"]["per_hour"], 72)
        self.assertIsNone(reward_rates(totals, 3700)["mathom_coins"]["per_hour"])

    def test_fellowship_xp_preserves_unknowns_from_earlier_session_schema(self):
        totals = metrics()
        record_metrics(totals, BATTLE)
        del totals["rewards"]["fellowship_xp"]
        self.assertEqual(reward_totals(totals)["fellowship_xp"], {
            "known_total": 0, "verified_receipts": 0, "unreadable_receipts": 1})
        record_metrics(totals, {**BATTLE, "rewards": {"fellowship_xp": 123}})
        self.assertEqual(totals["rewards"]["fellowship_xp"], {
            "known_total": 123, "verified_receipts": 1, "unreadable_receipts": 1})
        self.assertNotIn("fellowship_xp", totals["commanders"]["a"])


class MaintenanceTests(unittest.TestCase):
    def test_enabled_training_requires_an_exact_barracks_position(self):
        training = {"enabled": True, "queues": ["upper_left", "lower_right"],
                    "max_spend": {"grain": 100}, "max_units": 1}
        plan = {"session_id": "fixture", "training": training}
        self.assertEqual(validate_plan(plan), plan)
        unlimited = {**plan, "training": {**training, "max_units": None}}
        self.assertEqual(validate_plan(unlimited), unlimited)
        with self.assertRaisesRegex(ValueError, r"training\.queues.*Barracks positions"):
            validate_plan({**plan, "training": {**training, "queues": ["barracks-1"]}})

    def test_hybrid_exact_fill_respects_required_type_and_manual_quantities(self):
        result = allocate_troops({"include": ["B"], "exclude": ["C"], "manual": {"A": 2}, "auto_fill": True,
                                  "reserves": {"B": 2}, "global_reserve": 15},
                                 17, {"A": 1}, {"A": 10, "B": 7, "C": 5, "D": 10},
                                 {"A": 2, "B": 6, "C": 1, "D": 7}, {"A", "B", "C", "D"}, 5)
        self.assertEqual(result, {"a": 1, "b": 1, "d": 1})

    def test_manual_automatic_unavailable_and_impossible_allocations(self):
        fixture = (10, {}, {"A": 10, "B": 10}, {"A": 1, "B": 3}, {"A", "B"}, 10)
        self.assertEqual(allocate_troops({"manual": {"B": 3}}, *fixture), {"b": 3})
        self.assertEqual(allocate_troops({"auto_fill": True}, *fixture), {"a": 1, "b": 3})
        for policy in ({"include": ["C"]}, {"manual": {"B": 4}}, {"auto_fill": True, "exclude": ["A"]}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                allocate_troops(policy, *fixture)

    def test_commander_override_preserves_global_reserve_floor_and_required_types(self):
        policy = troop_override({"include": ["Militia"], "reserves": {"Militia": 100}, "manual": {"Militia": 2}},
                                {"include": ["Dwarven Footmen"], "reserves": {"militia": 30}})
        self.assertEqual(policy["reserves"]["militia"], 100)
        self.assertEqual(set(policy["include"]), {"Militia", "Dwarven Footmen"})
        self.assertEqual(policy["manual"], {"militia": 2})
        with self.assertRaises(ValueError):
            troop_override({"include": ["Militia"]}, {"exclude": ["militia"]})

    def test_troop_alias_preserves_inherited_floors_and_exclusions(self):
        policy = troop_override({"reserves": {"Guardians": 4300}}, {"reserves": {"Guardian": 4100}})
        self.assertEqual(policy["reserves"], {"guardian": 4300})
        with self.assertRaisesRegex(ValueError, "overlap"):
            troop_override({"include": ["Guardian"]}, {"exclude": ["Guardians"]})
        with self.assertRaisesRegex(ValueError, "excluded troop"):
            allocate_troops({"exclude": ["Guardians"], "auto_fill": True}, 100, {"Guardian": 10},
                            {"Guardian": 100}, {"Guardian": 1}, {"Guardian"}, 50)

    def test_single_troop_auto_fill_must_fit_exact_command_and_reserves(self):
        policy = {"include": ["Guardians"], "reserves": {"Guardians": 4162}, "auto_fill": True}
        observed = ({"Guardian": 6416}, {"Guardian": 4346}, {"Guardian": 2}, ["Guardian"])
        self.assertEqual(allocate_troops(policy, 13200, *observed, 184), {"guardian": 184})
        for capacity, cap in ((13201, 184), (13200, 183), (13202, 185)):
            with self.subTest(capacity=capacity, cap=cap), self.assertRaisesRegex(ValueError, "exact remaining"):
                allocate_troops(policy, capacity, *observed, cap)

    def test_ratio_uses_headcount_by_default_and_command_when_requested(self):
        policy = {"ratios": {"A": 32, "B": 29, "C": 39}}
        stock = {"A": 1000, "B": 1000, "C": 1000}
        costs = {"A": 1, "B": 2, "C": 3}
        self.assertEqual(allocate_troops(policy, 207, {}, stock, costs, stock, 300), {"a": 32, "b": 29, "c": 39})
        self.assertEqual(allocate_troops({**policy, "ratio_basis": "command"},
                                         600, {}, stock, costs, stock, 600), {"a": 192, "b": 87, "c": 78})
        self.assertEqual(allocate_troops(policy, 100, {}, stock, costs, stock, 100), {"a": 15, "b": 14, "c": 19})

    def test_ratio_refill_accounts_for_existing_army_and_protected_stock(self):
        policy = {"ratios": {"A": 50, "B": 50}, "reserves": {"B": 6}, "global_reserve": 16}
        setup = (20, {"A": 7, "B": 3}, {"A": 10, "B": 10, "C": 20}, {"A": 1, "B": 1, "C": 1}, ["A", "B", "C"])
        self.assertEqual(allocate_troops(policy, *setup, 10), {"a": 6, "b": 4})
        for settings in ({**policy, "global_reserve": 31}, {**policy, "reserves": {"B": 11, "A": 10}}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError, "ratio cannot fill"):
                allocate_troops(settings, *setup, 10)
        with self.assertRaisesRegex(ValueError, "outside the ratio"):
            allocate_troops(policy, 20, {"C": 1}, *setup[2:], 20)
        with self.assertRaisesRegex(ValueError, "command cost"):
            allocate_troops(policy, 20, {}, setup[2], {"A": 1}, setup[4], 20)

    def test_ratio_invalid_values_and_override_semantics(self):
        for raw in ({"ratios": {"A": 49, "B": 50}}, {"ratios": {"A": 99, "B": True}},
                    {"ratios": {"A": 99.001, "B": 0.999}}, {"ratios": {"A": 100}, "exclude": ["A"]},
                    {"ratios": {"A": 100}, "include": ["B"]}, {"ratios": {"A": 100}, "auto_fill": True},
                    {"ratios": {"A": 100}, "manual": {"A": 3}}, {"ratio_basis": "army"},
                    {"ratios": {"Guardian": 50, "Guardians": 50}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                troop_policy(raw)
        base = {"manual": {"A": 3}, "auto_fill": True, "include": ["A"], "reserves": {"B": 10}}
        ratio = {"ratios": {"A": 32.25, "B": 67.75}, "ratio_basis": "command"}
        merged = troop_override(base, ratio)
        self.assertEqual(merged["ratios"], ratio["ratios"])
        self.assertEqual(merged["reserves"], {"b": 10})
        self.assertEqual(merged["manual"], {})
        self.assertFalse(merged["auto_fill"])
        self.assertEqual(troop_override(merged, {"ratios": {"A": 100}})["ratios"], {"A": 100})
        self.assertEqual(troop_override(merged, {"ratios": {}, "manual": {"A": 3}})["manual"], {"a": 3})

    def test_ratio_solver_matches_exhaustive_small_weighted_allocations(self):
        names, shares, costs = ("a", "b", "c"), (32, 29, 39), (2, 4, 7)
        stock, current = {"a": 4, "b": 5, "c": 4}, {"a": 1}
        bounds = list(product(range(1, 6), range(1, 5), range(1, 5)))
        for basis, capacity, budget in product(("headcount", "command"), range(5, 28), (4, 6, 9)):
            with self.subTest(basis=basis, capacity=capacity, budget=budget):
                feasible = [row for row in bounds if sum(row) - 1 <= budget
                            and sum(count * cost for count, cost in zip(row, costs)) == capacity]
                scale = (sum(share * cost for share, cost in zip(shares, costs)),) * 3
                if basis == "command":
                    scale = tuple(100 * cost for cost in costs)

                def error(row):
                    return sum(abs(count * step - capacity * share) for count, step, share in zip(row, scale, shares))

                policy = {"ratios": dict(zip(names, shares)), "ratio_basis": basis, "reserves": {"b": 1}}
                args = (policy, capacity, current, stock, dict(zip(names, costs)), names, budget)
                if not feasible:
                    with self.assertRaises(ValueError):
                        allocate_troops(*args)
                    continue
                additions = allocate_troops(*args)
                final = tuple(current.get(name, 0) + additions.get(name, 0) for name in names)
                self.assertIn(final, feasible)
                self.assertEqual(error(final), min(map(error, feasible)))

    def test_training_timer_requires_an_authoritative_free_read(self):
        busy = {"id": "1", "state": "busy", "remaining_seconds": 240, "observed_at": 10}
        free = {"id": "1", "state": "free", "observed_at": 250}
        self.assertEqual(due_training_slot(busy, 10, []), ("wait", 250))
        self.assertEqual(due_training_slot(free, 250, ["1"]), ("reconcile", None))
        self.assertEqual(due_training_slot(free, 251, []), ("refresh", 251))
        self.assertEqual(due_training_slot(free, 250, []), ("can_plan", None))

    def test_training_batch_is_capped_and_needs_exact_queue_receipt(self):
        config = {"auto_fill": True, "include": ["Militia"], "exclude": ["Other"], "max_units": 50,
                  "resource_reserves": {"grain": 100}, "max_spend": {"grain": 30}, "unit_reserves": {"Militia": 5}}
        batch = choose_training(config, {"Militia": 0}, {"grain": 130}, {"grain": 10}, {},
                                {"Militia": 100}, {"Militia": {"grain": 2}})
        self.assertEqual(batch, {"troop": "Militia", "quantity": 10, "spend": {"grain": 20}})
        intent = {**batch, "queue_id": "1", "previous_job_id": "old", "at": 5}
        self.assertIsNone(reconcile_training(intent, {"id": "1", "state": "busy"}))
        self.assertIsNone(reconcile_training(intent, {**batch, "id": "1", "state": "busy", "job_id": "old", "observed_at": 7}))
        verified = reconcile_training(intent, {**batch, "id": "1", "state": "busy", "job_id": "new", "observed_at": 7})
        self.assertEqual(verified["observed_job_id"], "new")

    def test_observed_minimum_training_batch_never_rounds_up_through_caps(self):
        cost = {"wood": 14, "ore": 18, "grain": 24}
        budget = {"wood": 700, "ore": 900, "grain": 1200}
        config = {"quantities": {"Militia": 50}, "max_units": 50, "max_spend": budget,
                  "resource_reserves": {"grain": 100}}
        stock = {"Militia": 0}
        resources = {**budget, "grain": 1300}
        for limits, spent in (({"max_units": 1}, {}), ({"quantities": {"Militia": 49}}, {}),
                              ({}, {"ore": 1})):
            with self.subTest(limits=limits, spent=spent):
                self.assertIsNone(choose_training({**config, **limits}, stock, resources, spent, {}, {},
                                                  {"Militia": cost}, minimum_batches={"Militia": 50}))
        self.assertEqual(choose_training(config, stock, resources, {}, {}, {}, {"Militia": cost},
                                         minimum_batches={"Militia": 50}),
                         {"troop": "Militia", "quantity": 50, "spend": budget})

    def test_healing_threshold_reserve_and_owned_speedup_cap(self):
        policy = {"enabled": True, "threshold_percent": 80, "max_resource_spend": {"grain": 25},
                  "reserves": {"grain": 50}, "speedups": {"enabled": True, "max_items_per_session": 1, "keep_items": 3}}
        observation = {"capacity": 100, "used": 80, "heal_cost": {"grain": 20}, "heal_units": 20,
                       "resources": {"grain": 70}}
        self.assertFalse(apothecary_due(policy, None, 100))
        self.assertIsNone(choose_healing(policy, {**observation, "used": 79}, {}, 0))
        self.assertIsNone(choose_healing(policy, observation, {"grain": 6}, 0))
        self.assertEqual(choose_healing(policy, observation, {}, 0)["units"], 20)
        active = {**observation, "job_active": True, "remaining_seconds": 60, "owned_speedups": 4}
        self.assertEqual(choose_healing(policy, active, {}, 0), {"action": "owned_speedup", "items": 1})
        self.assertIsNone(choose_healing(policy, active, {}, 1))
        self.assertIsNone(choose_healing(policy, {**active, "owned_speedups": 3}, {}, 0))
