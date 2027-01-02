import unittest

from troop_roster import troop_roster_view


PLAN = {"refill": {"reserves": {"Guardians": 200}},
        "troops": {"reserves": {"Guardian": 230}, "commanders": {"Balin": {"reserves": {"Guardian": 250}}}}}
OBSERVED = {"commander": "Balin", "observed_at": 100, "capacity": 500,
            "army": {"Guardian": 50, "Dwarven Footmen": 100},
            "stock": {"Guardians": 300, "Dwarven Footmen": 500},
            "command_cost": {"Guardian": 2, "Dwarven Footmen": 1}, "complete_roster": True,
            "eligible": ["Guardian", "Dwarven Footmen"]}


class TroopRosterTests(unittest.TestCase):
    def test_reads_weighted_capacity_and_observed_stock_for_current_commander(self):
        view = troop_roster_view(PLAN, OBSERVED, "Balin", {"Guardians": 80}, now=103)
        self.assertEqual((view["status"], view["capacity"], view["used_command"],
                          view["projected_command"], view["remaining_command"]), ("current", 500, 200, 260, 240))
        guardian = next(row for row in view["rows"] if row["id"] == "guardian")
        self.assertEqual(guardian, {"id": "guardian", "name": "Guardian", "command_cost": 2, "army": 50,
                                    "stock": 300, "reserve": 250, "available": 50, "excluded": False,
                                    "eligible": True})
        bad = troop_roster_view(PLAN, OBSERVED, "Balin", {"Guardian": 110}, now=103)
        self.assertIn("troop reserve", bad["reason"])
        over = troop_roster_view(PLAN, OBSERVED, "Balin", {"Dwarven Footmen": 410}, now=103)
        self.assertEqual(over["remaining_command"], -10)
        self.assertIn("command capacity", over["reason"])

    def test_stale_other_commander_and_partial_rosters_have_no_projection(self):
        stale = troop_roster_view(PLAN, OBSERVED, "Balin", {"Guardians": 80}, now=110)
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["projected_command"])
        other = troop_roster_view(PLAN, OBSERVED, "Dáin", {"Guardians": 80}, now=103)
        self.assertEqual(other["status"], "unavailable")
        self.assertEqual(other["rows"], [])
        partial = troop_roster_view(PLAN, {**OBSERVED, "complete_roster": False,
                                         "stock": {}, "command_cost": {}}, "Balin", {}, now=103)
        self.assertFalse(partial["complete_roster"])
        self.assertIsNone(partial["used_command"])
        self.assertIsNone(partial["rows"][0]["stock"])
        self.assertIsNone(partial["rows"][0]["command_cost"])
        unknown = troop_roster_view(PLAN, OBSERVED, "Balin", {"Unseen unit": 10}, now=103)
        self.assertIsNone(unknown["projected_command"])
        self.assertNotIn("Unseen unit", [row["name"] for row in unknown["rows"]])
        unreadable = troop_roster_view(PLAN, {**OBSERVED, "army": {"Guardian": None},
                                            "stock": None, "command_cost": {"Guardian": None}}, "Balin", {}, now=103)
        self.assertFalse(unreadable["complete_roster"])
        self.assertIsNone(unreadable["used_command"])
        self.assertTrue(all(row["stock"] is None for row in unreadable["rows"]))

    def test_ratio_preview_uses_same_exact_allocator_and_reports_verified_inputs(self):
        plan = {"troops": {"ratios": {"Dwarven Footmen": 50, "Guardian": 50}}}
        view = troop_roster_view(plan, OBSERVED, "Balin", {}, now=103, refill_remaining=250)
        self.assertEqual(view["remaining_command"], 0)
        self.assertEqual(view["ratio"]["final_units"], {"dwarven footmen": 166, "guardian": 167})
        self.assertEqual(view["ratio"]["final_command"], {"dwarven footmen": 166, "guardian": 334})
        unknown = troop_roster_view(plan, OBSERVED, "Balin", {}, now=103)
        self.assertIsNone(unknown["projected_command"])
        self.assertIn("remaining refill budget", unknown["reason"])
        infeasible = troop_roster_view(plan, OBSERVED, "Balin", {}, now=103, refill_remaining=1)
        self.assertIsNone(infeasible["projected_command"])
        self.assertIn("cannot fill", infeasible["reason"])

    def test_manual_projection_preserves_required_types_and_unedited_counts(self):
        plan = {"troops": {"include": ["Guardian"]}}
        observed = {**OBSERVED, "army": {"Dwarven Footmen": 100}}
        view = troop_roster_view(plan, observed, "Balin", {"Dwarven Footmen": 110}, now=103)
        self.assertEqual(view["projected_command"], 112)
        invalid = troop_roster_view(plan, observed, "Balin", {"Guardian": 0}, now=103)
        self.assertIn("positive allocation", invalid["reason"])
