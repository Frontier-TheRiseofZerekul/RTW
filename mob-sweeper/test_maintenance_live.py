"""Replay maintenance transitions without an emulator or account."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import cv2
import numpy as np

from control import InputNotInvoked, read_object, validate_plan
from maintenance_flow import MaintenanceFlow, confirmation
from maintenance_live import GameMaintenance
from maintenance_ui import (
    TRAINING_COSTS, balance_floor, barracks_card, barracks_scroll_position, conscript_queue_troop, gold_slider_thumb,
    quote, reserve_near, training_progress, training_quote, treatment_plus_button, treatment_quote, treatment_rows,
    treatment_slider,
)
from sweeper import Reader, pt, recognition_frame


ROSTER_BOX = (520, 90, 1380, 597)
HEAL_DRAFT = [("Treat wounded soldiers 1/1", 970, 137), ("III Guard of...", 663, 182),
              ("Treat wounded soldiers 16/16", 970, 250), ("Herald", 644, 294),
              ("Treat wounded soldiers 4/4", 970, 361), ("Dúnedain", 661, 405)]
HEAL_ACTIVE = [("Wounded 0", 973, 124), ("In treatment 1/1", 978, 155), ("III Guard of...", 663, 169),
               ("Wounded 0", 973, 236), ("In treatment 16/16", 978, 266), ("Herald", 644, 280),
               ("Wounded 0", 973, 349), ("In treatment 4/4", 978, 379), ("Dúnedain", 661, 393)]
STOCK = 5482
COSTS = {"wood": 5400, "ore": 10800, "grain": 12000}
RESERVES = dict.fromkeys(COSTS, 100_000)
IDLE = {"visible_slots": dict.fromkeys(("upper_left", "upper_right", "lower_left", "lower_right"), "idle"),
        "running_slots": {}, "empty_draft": True, "draft": None}
ACTIVE_SLOT = {"remaining_seconds": 398}
BINDING = ["fixture", "game", 0]
ITEM = "Treatment Speed+ (3 hours)"


class GoldLevyReplay(unittest.TestCase):
    @unittest.skipUnless(os.getenv("RTW_LEVY_CAPTURE"), "saved Gold Levy panel was not supplied")
    def test_read_native_panel_and_local_controls_from_actual_frame(self):
        image = cv2.imread(os.environ["RTW_LEVY_CAPTURE"])
        self.assertIsNotNone(image)
        frame = recognition_frame(image, 1536)
        reader = Reader()
        driver = GameMaintenance(Mock(r=reader), pt, pt(80, 55))
        offer = driver.levy_panel(frame)
        self.assertEqual((offer["claims_remaining"], offer["claims_capacity"]), (5, 5))
        self.assertEqual((offer["free_gold"], offer["double_gold"], offer["double_cost_gems"]), (17200, 34400, 100))
        self.assertIsNone(offer["gold_owned"])
        self.assertTrue(offer["gems_owned"] >= 100)
        self.assertGreater(offer["controls"]["free"][0], offer["controls"]["double"][0])

    def test_native_receipt_refuses_wrong_gem_delta_and_schedules_real_cooldown(self):
        before, after = object(), object()
        bot = Mock()
        bot.last_frame_at = 100
        driver = GameMaintenance(bot, pt, pt(80, 55))
        driver.frame = Mock(return_value=before)
        driver.title = Mock(return_value=True)
        panel = {"claims_remaining": 0, "gems_owned": 400, "reset_in_seconds": 560}
        driver.levy_panel = Mock(side_effect=lambda image: {**panel, "gems_owned": 500} if image is before else panel)
        driver.observation = lambda **details: details
        bot.wait_for.side_effect = lambda accepted, **_: after if accepted(after) else None
        intent = {"claims_before": 1, "gems_before": 500, "gem_cost": 100,
                  "offer_id": "native-1", "mode": "double", "gold": 34400}
        receipt = driver.levy_receipt(intent)
        self.assertEqual(receipt["next_available_at"], 660)
        self.assertEqual(receipt["levy_receipt"]["mode"], "double")
        bot.tap.assert_not_called()

        panel["gems_owned"] = 390
        self.assertIsNone(driver.levy_receipt(intent))
        bot.tap.assert_not_called()


@unittest.skipUnless(os.getenv("RTW_RECALL_OFFER_CAPTURE"), "saved Recall Speed+ panel was not supplied")
class RecallOfferCapture(unittest.TestCase):
    def test_native_finish_control_has_no_exact_gem_quote(self):
        image = cv2.imread(os.environ["RTW_RECALL_OFFER_CAPTURE"])
        self.assertIsNotNone(image)
        reader = Reader(inference_threads=2)
        frame = recognition_frame(image, 640)
        offer = reader.maintenance_status(frame)
        self.assertEqual((offer["panel"], offer["remaining_seconds"]), ("recall_speedup", 49))
        self.assertTrue(offer["finish_now_visible"])
        self.assertIsNone(offer["gem_cost"])
        self.assertNotIn("point", offer)
        self.assertEqual([field["text"] for field in offer["visible_text"]], ["Finish NOW"])
        item = reader.recall_owned_offer(frame)
        self.assertEqual((item["item"], item["seconds"], item["count"]), ("Recall Speed+ (5 minutes)", 300, 8))
        self.assertIsNotNone(item["point"])


@unittest.skipUnless(os.getenv("RTW_EMPTY_OUTFIT_ARMY_CAPTURE"), "saved empty selected Army was not supplied")
class EmptyOutfitArmyCapture(unittest.TestCase):
    def test_empty_named_army_can_have_an_existing_zero_unit_slot(self):
        image = cv2.imread(os.environ["RTW_EMPTY_OUTFIT_ARMY_CAPTURE"])
        self.assertIsNotNone(image)
        reader = Reader(inference_threads=2)
        commander = "Aragorn II, King of Men"
        expected = {"commander": commander, "capacity": 72, "command_used": 0, "troop_count": 0,
                    "formations": 1, "in_town": True}
        for width in (1920, 1280, 640):
            with self.subTest(width=width):
                frame = recognition_frame(image, width)
                self.assertEqual(reader.army_refill_state(frame, commander), expected)
                self.assertIsNone(reader.army_refill_state(frame, "Balin"))
        full = recognition_frame(image, 1920)
        with patch.object(reader, "read", wraps=reader.read) as region_reads:
            self.assertEqual(reader.army_refill_state(full, commander), expected)
            boxes = [args[1:] for args, _ in region_reads.call_args_list]
            self.assertNotIn((1000, 12, 1455, 70), boxes)
        plan = validate_plan({"session_id": "survey", "selection": {"include": [commander]}})
        driver = GameMaintenance(Mock(r=reader, last_im=frame, frame_current=True, last_frame_at=100, plan=plan),
                                 pt, pt(80, 55))
        driver.select_refill_army = Mock(return_value=frame)
        stock = {"positioned_labels": ["Fixture troop"], "visible_reserves": {"Fixture troop": 0},
                 "command_cost_hundredths": {}}
        driver.open_selected_outfit = Mock(return_value=(frame, stock))
        driver.close_verified_outfit = Mock(return_value=frame)
        result = driver.observe_native_refill(commander)
        self.assertEqual(result["reason"], "existing formation reserves unavailable; needs exact Outfit")
        self.assertIsNone(driver.prepared)
        driver.bot.tap.assert_not_called()
        stock["visible_reserves"]["Fixture troop"] = 250
        result = driver.observe_native_refill(commander)
        self.assertTrue(result["ready"])
        self.assertEqual(result["troop_count"], 0)
        self.assertEqual(driver.prepared[1]["formations_before"], 1)
        driver.bot.tap.assert_not_called()


@unittest.skipUnless(os.getenv("RTW_SELECTED_OUTFIT_CAPTURE"), "saved selected Outfit was not supplied")
class SelectedOutfitCapture(unittest.TestCase):
    def test_outfit_binds_reserves_to_verified_heading_when_broad_name_is_distorted(self):
        image = cv2.imread(os.environ["RTW_SELECTED_OUTFIT_CAPTURE"])
        self.assertIsNotNone(image)
        reader = Reader(inference_threads=2)
        frame = recognition_frame(image, 1920)
        commander = "Aragorn II, King of Men"
        stock = reader.outfit_reserve_status(frame, expected=commander)
        self.assertEqual(stock["commander"], commander)
        self.assertEqual(stock["command"], {"used": 0, "capacity": 72})
        self.assertGreater(stock["visible_reserves"]["Guardian"], 0)
        self.assertGreater(stock["visible_reserves"]["Guard of the Tower"], 0)
        self.assertIsNone(reader.outfit_reserve_status(frame, expected="Balin"))
        self.assertEqual(reader.outfit_save_control(frame), (.9375, .875))
        rows = reader.outfit_quantity_rows(frame)
        self.assertEqual([(row["count"], row["maximum"]) for row in rows], [(0, 3600)])
        self.assertAlmostEqual(rows[0]["remove"][0], 732, delta=4)
        self.assertIsNotNone(gold_slider_thumb(frame, pt, *rows[0]["rail"]))
        opening = Path(os.environ["RTW_SELECTED_OUTFIT_CAPTURE"]).with_name("frame-1798896544329061.png")
        if opening.exists():
            moving = recognition_frame(cv2.imread(str(opening)), 1920)
            self.assertIsNone(reader.outfit_save_control(moving))
            self.assertIsNone(reader.outfit_quantity_rows(moving))


@unittest.skipUnless(os.getenv("RTW_BARRACKS_ACCEPTANCE_CAPTURE"), "saved Barracks acceptance was not supplied")
class BarracksAcceptanceCapture(unittest.TestCase):
    def test_native_notice_verifies_the_submitted_named_batch_without_reopening_conscript(self):
        path = Path(os.environ["RTW_BARRACKS_ACCEPTANCE_CAPTURE"])
        image = recognition_frame(cv2.imread(str(path)), 640)
        reader = Reader(inference_threads=2)
        intent = {"kind": "training", "queue_id": "upper_left", "previous_job_id": None,
                  "troop": "Guardian", "quantity": 50, "training_stock_before": 2229,
                  "training_duration_seconds": 65, "verified_ui": True, "at": 1798896378.003874}
        bot = Mock(r=reader, last_im=image, last_frame_at=1798896387.332, frame_current=True, previous_input=12)
        driver = GameMaintenance(bot, pt, pt(80, 55))
        driver.opened = "Conscript"
        driver.training_intent = (intent["queue_id"], intent["at"], bot.previous_input)
        driver.open_conscript = Mock(return_value=None)
        observed = driver.training_receipt(intent)
        self.assertEqual(driver.opened, "Barracks")
        self.assertEqual(observed["observed_at"], bot.last_frame_at)
        self.assertEqual(observed["next_training_check_at"], intent["at"] + 65)
        proof = confirmation(intent, observed)
        self.assertEqual(proof["source"], "native Barracks acceptance")
        self.assertIsNone(proof["remaining_seconds"])
        self.assertFalse(proof["wallet_delta_verified"])
        driver.open_conscript.assert_not_called()

        for changed in ({"troop": "Herald"}, {"quantity": 100}, {"at": bot.last_frame_at + 1}):
            with self.subTest(changed=changed):
                self.assertIsNone(driver.barracks_training_notice(image, {**intent, **changed}))
        adjacent = path.with_name("finding-2-frame-1.jpg")
        if adjacent.exists():
            no_notice = recognition_frame(cv2.imread(str(adjacent)), 640)
            self.assertIsNone(driver.barracks_training_notice(no_notice, intent))
        bot.previous_input += 1
        self.assertIsNone(driver.training_receipt(intent))
        driver.open_conscript.assert_called_once_with(image)
        bot.tap.assert_not_called()


class MaintenanceReplay(unittest.TestCase):
    def test_merged_training_reserve_recovers_the_exact_label_location(self):
        tokens = [("Reserves3,300", 1069, 455), ("Reserves", 535, 392), ("6,919", 661, 391)]
        narrow = Mock(return_value=[("Reserves", 1011, 456)])
        self.assertEqual(reserve_near(tokens, (1018, 445), 3300, read_label=narrow), (1011, 456))
        narrow.assert_called_once_with(949, 441, 1064, 469)
        self.assertIsNone(reserve_near(tokens, (1018, 445), 6900, read_label=narrow))
        self.assertIsNone(reserve_near(tokens, (650, 445), 3300, read_label=narrow))
        narrow.return_value = [("Reserves", 1011, 456), ("Reserves", 1001, 456)]
        self.assertIsNone(reserve_near(tokens, (1018, 445), 3300, read_label=narrow))

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "maintenance_receipts.json"
        self.clock = 100
        self.plan = validate_plan({
            "session_id": "fixture",
            "apothecary": {"enabled": True, "threshold_percent": 0,
                           "reserves": {"grain": 1000}, "max_resource_spend": {"grain": 1000},
                           "speedups": {"enabled": True, "keep_items": 2, "max_items_per_session": 1}},
            "training": {"enabled": True, "queues": ["upper_left"], "quantities": {"Guardian": 300},
                         "max_units": 300, "max_spend": COSTS.copy()},
        })
        self.flow = self.journal()
        self.reader = Mock(spec=Reader)
        self.reader.treatment_action_enabled.return_value = True
        self.bot = Mock(r=self.reader, plan=self.plan, maintenance=self.flow, frame_current=True)
        self.bot.now.side_effect = lambda: self.clock
        self.bot.last_frame_at = self.clock
        self.bot.wait_for.side_effect = lambda predicate, limit: self.bot.last_im if predicate(self.bot.last_im) else None
        self.driver = GameMaintenance(self.bot, lambda x, y: (x, y), (40, 50))
        self.reader.display_seconds.side_effect = Reader.display_seconds

    def journal(self):
        return MaintenanceFlow(self.path, BINDING, lambda: self.clock)

    def scene(self, frame):
        self.bot.last_im = frame
        self.bot.last_frame_at = self.clock

    def test_native_refill_handles_the_dialog_once_and_verifies_the_selected_army(self):
        before = {"commander": "Dáin Ironfoot", "capacity": 66, "command_used": 55, "troop_count": 5464,
                  "formations": 1, "in_town": True}
        after = {**before, "command_used": 66, "troop_count": 6600}
        self.plan["selection"] = {"include": [before["commander"]]}
        self.scene("army")
        self.driver.select_refill_army = Mock(side_effect=lambda commander: self.bot.last_im)
        self.driver.open_selected_outfit = Mock(return_value=None)
        self.reader.army_refill_state.side_effect = lambda frame, _: {"army": before, "filled": after}.get(frame)
        self.reader.army_refill_control.return_value = (1353, 604)
        self.reader.army_auto_confirmation.side_effect = lambda frame, *, controls: (
            {"OK": (862, 574), "Cancel": (595, 573)} if frame == "prompt" else None)

        def tap(point, *, mutation, verified_frame):
            intent = read_object(self.path, {})["pending"]
            self.assertEqual(intent["commander"], before["commander"])
            self.assertTrue(mutation)
            self.scene({("army", (1353, 604)): "prompt", ("prompt", (862, 574)): "filled"}
                       [(verified_frame, point)])

        self.bot.tap.side_effect = tap
        self.assertEqual(self.flow.step("refill", self.plan, "revision", self.driver, lambda: None,
                                        subject="dain ironfoot"), "maintenance verified")
        self.assertEqual(self.flow.totals("fixture")["refill_units"], 1136)
        entry = self.flow.next_check("fixture", "revision", "refill", "dain ironfoot")
        self.assertEqual(entry["full_troops"], 6600)
        self.flow.invalidate_refill("fixture", "revision", "dain ironfoot")
        entry = self.flow.next_check("fixture", "revision", "refill", "dain ironfoot")
        self.assertNotIn("full_troops", entry)
        self.assertEqual(entry["at"], self.clock)
        self.assertEqual(self.bot.tap.call_count, 2)
        self.driver.open_selected_outfit.assert_not_called()
        self.assertIsNone(self.flow.pending)

    def empty_outfit_replay(self, *, wrong_stage=False, stale_stock=False):
        commander = "Fixture Commander"
        self.plan["selection"] = {"include": [commander]}
        self.plan["troops"] = {"manual": {"Guardian": 300, "Herald": 12, "Dúnedain": 35},
                               "exclude": ["Eagles"], "reserves": {"Guardian": 20}}
        before = {"commander": commander, "capacity": 72, "command_used": 0, "troop_count": 0,
                  "formations": 1, "in_town": True}
        stock = {"Guardian": 325, "Herald": 58, "Dúnedain": 140, "Eagles": 10}
        names = {"empty": [], "first": ["Dúnedain"], "second": ["Dúnedain", "Guardian"],
                 "third": ["Dúnedain", "Guardian", "Herald"]}
        saved_stock = {**stock, "Guardian": 26 if stale_stock else 25, "Herald": 46, "Dúnedain": 105}
        points = {label: (x, 670) for label, x in zip(stock, (415, 627, 1053, 200))}

        def panel(stage):
            labels = names.get(stage, names["third"] if stage == "readback" else [])
            if wrong_stage and stage == "second":
                labels = ["Dúnedain", "Eagles"]
            return {"commander": commander, "command": {"used": len(labels), "capacity": 72},
                    "visible_reserves": saved_stock if stage == "readback" else stock,
                    "command_cost_hundredths": dict.fromkeys(stock, 1), "command_capacity_hundredths": 7200,
                    "positioned_labels": labels, "reserve_points": points}

        def quantity(count, x, y):
            return {"count": count, "maximum": 3600, "remove": (x, y), "rail": (x - 214, x - 48, y + 24)}

        selections = [quantity(35, 730, 280), quantity(300, 870, 390), quantity(12, 1005, 480)]
        quantities = {"outfit": [quantity(0, 730, 280)], "empty": [],
                      **{stage: selections[:n] for n, stage in enumerate(("first", "second", "third"), 1)}}
        self.driver.select_refill_army = Mock(side_effect=lambda _: self.bot.last_im)
        self.reader.outfit_reserve_status.side_effect = lambda stage, *, expected=None: panel(stage)
        self.reader.outfit_quantity_rows.side_effect = lambda stage: quantities.get(stage)
        self.reader.outfit_save_control.side_effect = lambda stage: (.9375, .875) if stage == "third" else None
        self.reader.army_refill_state.side_effect = lambda stage, _: {
            "army": before, "saved": {**before, "command_used": 3, "troop_count": 347, "formations": 3},
        }.get(stage)

        def outfit(stage, selected):
            self.assertEqual(selected, commander)
            opening = {"army": "outfit", "saved": "readback"}[stage]
            self.scene(opening)
            self.driver.opened = "Outfit"
            return opening, panel(opening)

        def tap(point, *, mutation=False, verified_frame):
            if mutation:
                self.assertEqual((verified_frame, point), ("third", (.9375, .875)))
                self.assertEqual(read_object(self.path, {})["pending"]["allocation"],
                                 {"guardian": 300, "herald": 12, "dunedain": 35})
                self.scene("saved")
            else:
                self.assertEqual((verified_frame, point), ("outfit", pt(730, 280)))
                self.assertIsNone(read_object(self.path, {}).get("pending"))
                self.scene("empty")

        def drag(start, end, duration, *, verified_frame):
            card, next_stage = {"empty": ("Dúnedain", "first"), "first": ("Guardian", "second"),
                                "second": ("Herald", "third")}[verified_frame]
            self.assertEqual(start, pt(*points[card]))
            self.assertEqual(start[0], end[0])
            self.assertIsNone(read_object(self.path, {}).get("pending"))
            self.scene(next_stage)

        self.driver.open_selected_outfit = Mock(side_effect=outfit)
        self.driver.point = pt
        self.bot.tap.side_effect = tap
        self.bot.swipe.side_effect = drag
        self.scene("army")
        return self.flow.step("refill", self.plan, "revision", self.driver, lambda: None, subject="fixture commander")

    def test_empty_army_uses_three_configured_native_troops_and_saves_once(self):
        self.assertEqual(self.empty_outfit_replay(), "maintenance verified")
        self.assertEqual(self.bot.swipe.call_count, 3)
        self.assertEqual(self.bot.tap.call_count, 2)
        self.assertEqual(self.flow.totals("fixture")["refill_units"], 347)
        self.assertIsNone(self.flow.pending)

    def test_wrong_native_outfit_membership_never_saves(self):
        self.assertEqual(self.empty_outfit_replay(wrong_stage=True),
                         "new named Outfit placement or its native quantity could not be verified")
        self.assertEqual(self.bot.swipe.call_count, 2)
        self.assertEqual(self.bot.tap.call_count, 1)
        self.assertIsNone(self.flow.pending)

    def test_saved_outfit_with_unmatched_reserve_remains_pending_across_restart(self):
        self.assertEqual(self.empty_outfit_replay(stale_stock=True), "pending maintenance has no exact receipt")
        self.assertEqual(self.journal().pending["allocation"], {"guardian": 300, "herald": 12, "dunedain": 35})
        self.assertEqual(self.journal().totals("fixture")["refill_units"], 0)
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_refill_reads_a_named_army_even_when_the_roster_count_is_clipped(self):
        self.scene("lower roster")
        self.driver.title = Mock(side_effect=lambda frame, label: label == "Army")
        self.driver.open = Mock(return_value="lower roster")
        selected = {"commander": "Isildur", "troop_count": 6085}
        self.reader.army_refill_state.side_effect = lambda frame, _: selected if frame == "selected" else None
        self.bot.visible_army_rows.side_effect = lambda frame: ([{"name": "Isildur", "troop_count": None}]
                                                               if frame == "upper roster" else [{"name": "Faramir"}])

        def scroll(names, *, up, **kwargs):
            self.assertEqual(names, {"Faramir"})
            self.scene("upper roster" if up else "lower roster")
            return self.bot.last_im

        def select(frame, commander):
            self.assertEqual((frame, commander), ("upper roster", "Isildur"))
            self.scene("selected")
            return True

        self.bot.scroll_armies.side_effect = scroll
        self.bot.tap_army_row.side_effect = select
        self.assertEqual(self.driver.select_refill_army("Isildur"), "selected")
        self.bot.scroll_armies.assert_called_once()
        self.assertTrue(self.bot.scroll_armies.call_args.kwargs["up"])
        self.bot.tap_army_row.assert_called_once_with("upper roster", "Isildur")
        self.bot.tap.assert_not_called()
        progress = [call.args[0] for call in self.bot.mark_workflow_progress.call_args_list]
        self.assertEqual(progress, [("town roster", frozenset({"faramir"})),
                                    ("town roster", frozenset({"isildur"})),
                                    ("selected town army", "isildur")])

    def test_refill_uses_the_shared_building_entry_without_a_separate_march_scene_probe(self):
        self.scene("map")
        self.driver.title = Mock(side_effect=lambda frame, label: frame == "town army" and label == "Army")
        self.driver.open = Mock(return_value="town army")
        state = {"commander": "Isildur", "troop_count": 6085}
        self.reader.army_refill_state.return_value = state
        self.assertEqual(self.driver.select_refill_army("Isildur"), "town army")
        self.driver.open.assert_called_once_with("Army")
        self.bot.is_army_screen.assert_not_called()
        self.bot.leave_army_search.assert_not_called()
        self.reader.army_refill_state.assert_called_once_with("town army", "Isildur")
        self.bot.mark_workflow_progress.assert_called_once_with(("selected town army", "isildur"))
        self.bot.tap.assert_not_called()

    def test_refill_reads_the_outfit_stock_once_after_the_verified_army(self):
        commander = "Isildur"
        self.plan["refill"] = {"reserves": {"Guardian": 20}}
        before = {"commander": commander, "capacity": 74, "command_used": 46, "troop_count": 4469,
                  "formations": 2, "in_town": True}
        self.scene("army")
        self.driver.select_refill_army = Mock(return_value="army")
        self.driver.title = Mock(side_effect=lambda frame, label: frame in ("army", "returned") and label == "Army")
        self.driver.text = Mock(return_value=(1350, 785))
        self.reader.army_refill_state.return_value = before
        self.reader.army_refill_control.return_value = (1350, 605)
        self.reader.outfit_commander.return_value = commander
        self.reader.army_auto_confirmation.return_value = None
        stock = {"panel": "outfit_reserves", "commander": commander, "positioned_labels": ["Herald", "Guardian"],
                 "visible_reserves": {"Herald": 90, "Guardian": 250}, "command_cost_hundredths": {"Guardian": 1}}
        self.reader.outfit_reserve_status.side_effect = lambda frame, **_: stock if frame == "outfit" else None
        actions = {("army", (1350, 720)): "outfit", ("outfit", self.driver.back): "returned"}
        self.bot.tap.side_effect = lambda point, *, verified_frame: self.scene(actions[(verified_frame, point)])

        quote = self.driver.observe_native_refill(commander)
        self.assertEqual(quote["positioned_stock"], {"Herald": 90, "Guardian": 250})
        self.assertTrue(quote["positioned_stock_complete"])
        self.reader.outfit_reserve_status.assert_called_once_with("outfit", expected=commander)
        self.assertEqual(self.driver.prepared[2:], ((1350, 605), "returned"))
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_conscript_exit_discards_exact_draft_and_recovers_the_world_map(self):
        modal = [("Tip", 728, 243), ("There are units about to be conscripted, exit", 722, 386),
                 ("anyway?", 729, 420), ("Cancel", 595, 573), ("OK", 861, 573)]
        self.scene("exit")
        self.reader.read.side_effect = lambda frame, *_: modal if frame == "exit" else []
        labels = {("barracks", "^Barracks$"): (280, 57), ("city", "^Main Hall$"): (750, 226)}
        self.reader.find_text.side_effect = lambda frame, label, _: labels.get((frame, label))
        actions = {("exit", (861, 573)): "barracks", ("barracks", self.driver.back): "city",
                   ("city", self.driver.back): "map"}
        self.bot.tap.side_effect = lambda point, *, verified_frame: self.scene(actions[(verified_frame, point)])
        self.bot.wait_for_search_surface.side_effect = lambda: self.bot.last_im if self.bot.last_im == "map" else None
        self.bot.maintenance = Mock(pending={"kind": "training"})
        self.assertFalse(self.driver.resume_from_conscript_exit("exit"))
        self.bot.tap.assert_not_called()

        self.bot.maintenance = self.flow
        self.assertTrue(self.driver.resume_from_conscript_exit("exit"))
        self.assertEqual([call.args[0] for call in self.bot.tap.call_args_list],
                         [(861, 573), self.driver.back, self.driver.back])
        self.assertEqual(self.bot.last_im, "map")
        self.assertIsNone(self.driver.opened)
        self.bot.tap.reset_mock()
        modal[1] = ("Conscript these units, continue", 722, 386)
        self.scene("exit")
        self.assertTrue(self.driver.resume_from_conscript_exit("exit"))
        self.bot.tap.assert_not_called()

    def test_open_conscript_draft_only_uses_back_and_exact_discard_controls(self):
        modal = [("Tip", 728, 243), ("There are units about to be conscripted, exit", 722, 386),
                 ("anyway?", 729, 420), ("Cancel", 595, 573), ("OK", 861, 573)]
        labels = {("draft", "^Conscript$"): (280, 57), ("barracks", "^Barracks$"): (280, 57),
                  ("city", "^Main Hall$"): (750, 226)}
        self.scene("draft")
        self.reader.read.side_effect = lambda frame, *_: modal if frame == "exit" else []
        self.reader.find_text.side_effect = lambda frame, label, _: labels.get((frame, label))
        actions = {("draft", self.driver.back): "exit", ("exit", (861, 573)): "barracks",
                   ("barracks", self.driver.back): "city", ("city", self.driver.back): "map"}
        self.bot.tap.side_effect = lambda point, *, verified_frame: self.scene(actions[(verified_frame, point)])
        self.bot.wait_for_search_surface.side_effect = lambda: self.bot.last_im if self.bot.last_im == "map" else None
        self.bot.maintenance = Mock(pending={"kind": "training"})
        self.assertFalse(self.driver.resume_from_conscript_exit("draft"))
        self.bot.tap.assert_not_called()

        self.bot.maintenance = self.flow
        self.assertTrue(self.driver.resume_from_conscript_exit("draft"))
        self.assertEqual([call.kwargs["verified_frame"] for call in self.bot.tap.call_args_list],
                         ["draft", "exit", "barracks", "city"])
        self.assertEqual(self.bot.last_im, "map")

    def test_scoped_treatment_quote_rejects_an_ambiguous_digit_separator(self):
        reader = Reader.__new__(Reader)
        reader.read = Mock(return_value=[("Treat", 1156, 744), ("2.292/2.1m", 1080, 643),
                                         ("00:09:33", 1270, 643)])
        reader.read_fixed_line = Mock(side_effect=["2,292|2.1m", "00:09:33"])
        result = reader.treatment_footer("frame")
        self.assertIsNone(result["draft"])
        self.assertIsNone(result["quote"])

    def test_levy_surveys_the_home_entry_without_tapping_it(self):
        self.scene("map")
        self.driver.home = ("Owner", (566, 930))
        self.bot.go_anchor.side_effect = lambda *_, **__: self.scene("card") or True
        self.bot.tap.side_effect = lambda *_, **__: self.scene("city")
        hits = {("card", "^Enter$", (850, 340, 1300, 420)): (1090, 370),
                ("city", "^Main Hall$", (600, 168, 900, 263)): (750, 226),
                ("city", "^Gold Levy$", (300, 445, 510, 540)): (400, 490)}
        self.reader.find_text.side_effect = lambda frame, label, box: hits.get((frame, label, box))
        result = self.driver.inspect_levy()
        self.assertEqual((result["panel"], result["entry_position"]), ("gold_levy_entry", [400, 490]))
        self.bot.go_anchor.assert_called_once_with("home", frame="map", owner="Owner", expected_home=(566, 930))
        self.bot.tap.assert_called_once_with((1090, 370), verified_frame="card")
        self.bot.tap.reset_mock()
        self.assertEqual(self.driver.inspect_levy(), result)
        self.bot.tap.assert_not_called()

    def test_recall_survey_requires_exact_reverse_route_after_one_focus(self):
        self.scene("map")
        expected = {"origin": [565, 942], "destination": [566, 930]}
        route = {"commander": "Balin", "source": expected["origin"], "destination": expected["destination"]}
        portrait = [2] * 75
        self.bot.search_scene.return_value = "map"
        self.bot.tap.side_effect = lambda *_, **__: self.scene("focus")
        self.reader.focused_march_route.side_effect = lambda frame: route if frame == "focus" else None
        self.reader.focused_march_countdown.return_value = None
        self.reader.matching_return_shortcut.return_value = 440
        self.reader.march_shortcut_countdowns.return_value = [(440, 105)]
        result = self.driver.inspect_recall("Balin", expected, portrait)
        self.assertEqual((result["panel"], result["remaining_seconds"]), ("returning_army", 105))
        self.assertEqual(result["timer_source"], "matching shortcut countdown")
        self.bot.tap.assert_called_once_with((58, 440), verified_frame="map")
        self.reader.matching_return_shortcut.assert_called_with("focus", portrait)

        self.bot.tap.reset_mock()
        wrong = {"origin": expected["destination"], "destination": expected["origin"]}
        self.assertIsNone(self.driver.inspect_recall("Balin", wrong, None))
        self.reader.focused_march_countdown.return_value = 0
        self.assertIsNone(self.driver.inspect_recall("Balin", expected, None))
        self.reader.focused_march_countdown.return_value = 105
        self.bot.is_current_frame.return_value = False
        self.assertIsNone(self.driver.inspect_recall("Balin", expected, None))
        self.bot.tap.assert_not_called()

    def test_owned_recall_records_the_intent_before_one_use_and_reconciles_the_timer(self):
        self.exercise_owned_recall(miss_first_receipt=False)

    def test_owned_recall_reconciles_after_a_durable_receipt_retry_without_repeating_use(self):
        self.exercise_owned_recall(miss_first_receipt=True)

    def test_recall_offer_survey_waits_for_the_actual_sheet(self):
        route = {"panel": "returning_army", "commander": "Balin", "remaining_seconds": 159}
        finish = {"remaining_seconds": 157, "finish_now_visible": True, "gem_cost": None, "visible_text": []}
        self.driver.inspect_recall = Mock(return_value=route)
        self.driver.return_speedup_entry = Mock(return_value=(9, 7))
        self.reader.recall_finish_option.side_effect = {"return offer": finish}.get
        self.reader.read.return_value = []
        self.bot.shot.side_effect = lambda: self.bot.last_im
        self.bot.is_current_frame.side_effect = lambda frame: frame is not None and frame == self.bot.last_im

        def wait_for(predicate, *, limit):
            for frame in ("focused return", next_frame):
                self.scene(frame)
                if predicate(frame):
                    return frame
            return None

        self.bot.wait_for.side_effect = wait_for
        for next_frame in ("focused return", "return offer"):
            with self.subTest(next_frame=next_frame):
                self.scene("focused return")
                self.bot.tap.reset_mock()
                seen = self.driver.inspect_recall_offer("Balin", {}, None)
                self.bot.tap.assert_called_once_with((9, 7), verified_frame="focused return")
                if next_frame == "focused return":
                    self.assertEqual(seen["panel"], "returning_army")
                else:
                    self.assertEqual(seen["panel"], "return_speedup_offer")
                    self.assertEqual(seen["remaining_seconds"], 157)
                    self.assertIsNone(seen["gem_cost"])
                    self.assertNotIn("point", seen)
        self.bot.shot.assert_not_called()

    def test_unpriced_finish_now_defers_without_a_payment_input(self):
        self.plan["selection"] = {"include": ["Balin"]}
        self.plan["recall_speedups"] = {"enabled": True, "instant": True, "gems_enabled": True, "keep_items": 9}
        route = {"origin": [565, 942], "destination": [566, 930]}
        order = {"commander": "Balin", "coordinates": route["origin"], "home": route["destination"], "attempted_at": 20.0}
        roster = {"named": {"balin"}, "verified_auto": set(), "reserved": [], "return_routes": {"balin": route}}
        self.scene("focused return")
        self.bot.current_return_orders.return_value = {"balin": order}
        self.bot.current_return_routes.return_value = {"balin": route}
        self.bot.maintenance_roster.return_value = roster
        self.bot.search_scene.return_value = "map"
        self.bot.is_current_frame.side_effect = lambda frame: frame is not None and frame == self.bot.last_im
        self.driver.inspect_recall = Mock(return_value={"commander": "Balin", "remaining_seconds": 49})
        self.driver.return_speedup_entry = Mock(return_value=(9, 7))
        self.reader.recall_owned_offer.return_value = {"item": "Recall Speed+ (5 minutes)", "count": 8,
                                                        "seconds": 300, "remaining_seconds": 48, "point": (8, 6)}
        self.reader.recall_finish_option.return_value = {"remaining_seconds": 48, "finish_now_visible": True,
                                                          "gem_cost": None, "visible_text": []}
        self.bot.tap.side_effect = lambda *_, **__: self.scene("return offer")
        outcome = self.flow.step("recall_speedup", self.plan, "rev", self.driver, lambda: None,
                                 subject="balin", roster=roster)
        self.assertIn("Finish NOW shows no verified gem quote", outcome)
        self.assertIsNone(self.flow.pending)
        self.assertEqual(self.flow.data["receipts"], [])
        self.assertEqual(self.reader.recall_owned_offer.call_count, 1)
        self.bot.tap.assert_called_once_with((9, 7), verified_frame="focused return")

    def exercise_owned_recall(self, *, miss_first_receipt):
        self.plan["selection"] = {"include": ["Balin"]}
        self.plan["recall_speedups"] = {"enabled": True, "instant": True, "gems_enabled": True}
        self.scene("focused return")
        route = {"origin": [565, 942], "destination": [566, 930]}
        order = {"commander": "Balin", "coordinates": route["origin"], "home": route["destination"], "attempted_at": 20.0}
        self.bot.current_return_orders.return_value = {"balin": order}
        self.bot.current_return_routes.return_value = {"balin": route}
        roster = {"named": {"balin"}, "verified_auto": set(), "reserved": [], "return_routes": {"balin": route}}
        self.bot.maintenance_roster.return_value = roster
        self.bot.search_scene.return_value = "map"
        self.driver.inspect_recall = Mock(return_value={"commander": "Balin", "remaining_seconds": 159})
        self.driver.return_speedup_entry = Mock(return_value=(9, 7))
        offer = {"item": "Recall Speed+ (5 minutes)", "count": 9, "seconds": 300, "remaining_seconds": 159, "point": (8, 6)}
        frames = {"item offer": offer, "after use": {**offer, "count": 8, "remaining_seconds": 0}}
        self.reader.recall_owned_offer.side_effect = frames.get

        def tap(point, *, mutation=False, verified_frame):
            if mutation:
                intent = read_object(self.path, {})["pending"]
                self.assertEqual((intent["commander"], intent["origin"], intent["owned_before"]), ("Balin", route["origin"], 9))
                self.assertEqual((point, verified_frame), ((8, 6), "item offer"))
                self.scene("receipt not yet readable" if miss_first_receipt else "after use")
            else:
                self.assertEqual((point, verified_frame), ((9, 7), "focused return"))
                self.scene("item offer")

        self.bot.tap.side_effect = tap
        result = self.flow.step("recall_speedup", self.plan, "rev", self.driver, lambda: None,
                                subject="balin", roster=roster)
        if miss_first_receipt:
            self.assertEqual(result, "pending maintenance has no exact receipt")
            self.assertEqual(self.flow.pending["receipt_misses"], 1)
            self.clock = self.flow.pending["receipt_retry_at"]
            self.scene("after use")
            reopened = self.journal()
            self.assertIsNone(self.driver.owned_recall_receipt({**reopened.pending, "origin": [563, 942]}))
            result = reopened.reconcile(self.driver)
            self.flow = reopened
        self.assertEqual(result, "maintenance verified")
        self.assertEqual(self.flow.totals("fixture")["recall_speedups"], 1)
        self.assertEqual(self.flow.totals("fixture")["recall_gems"], 0)
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_maintenance_deferral_preserves_a_verified_native_search_panel(self):
        self.scene("Mobs search")
        self.bot.search_scene.return_value = "search"
        self.reader.army_order_footer_visible.return_value = False
        self.assertTrue(self.driver.return_to_sweep(self.bot.action_allowed))
        self.reader.army_order_footer_visible.return_value = True
        self.assertFalse(self.driver.return_to_sweep(self.bot.action_allowed))
        self.bot.tap.assert_not_called()

    def test_rejected_prepared_controls_clear_unsent_maintenance_intent(self):
        self.simulate_heal("receipt")
        observe = self.driver.observe

        def replace_confirmed_frame(kind, subject):
            result = observe(kind, subject)
            self.scene("unexpected screen")
            return result

        with patch.object(self.driver, "observe", side_effect=replace_confirmed_frame):
            with self.assertRaisesRegex(InputNotInvoked, "prepared controls"):
                self.flow.step("heal", self.plan, "revision", self.driver, self.bot.action_allowed)
        self.assertIsNone(self.journal().pending)
        self.assertEqual(self.journal().data["receipts"], [])
        self.bot.tap.assert_called_once()

    def test_named_outfit_inspection_separates_navigation_from_draft_controls(self):
        self.scene("army")
        self.driver.open = Mock(return_value="army")
        stock = {"panel": "outfit_reserves", "commander": "Isildur", "complete_roster": False}
        self.reader.outfit_reserve_status.side_effect = lambda frame, expected=None: (
            stock if frame == "outfit" and expected in (None, stock["commander"]) else None)
        names = {"army": "Balin", "selected": "Isildur", "outfit": "Isildur"}
        self.reader.outfit_commander.side_effect = lambda frame, **_: names.get(frame)
        prior = {"commander": "Isildur", "troop_count": 0, "command_used": 0,
                 "capacity": 73, "formations": 0, "in_town": True}
        self.reader.army_refill_state.side_effect = lambda frame, _: prior if frame == "selected" else None
        self.reader.find_text.side_effect = lambda im, text, box: (1330, 780) if text == "^Outfit$" else (220, 55)
        self.bot.visible_army_rows.return_value = [{"name": "Isildur"}]
        self.bot.tap_army_row.side_effect = lambda *_: self.scene("selected") or True
        self.bot.tap.side_effect = lambda *_, **__: self.scene("outfit")
        self.assertEqual(self.driver.inspect_outfit("Isildur"), {**stock, "selected_army_before": prior})
        self.bot.tap_army_row.assert_called_once_with("army", "Isildur")
        self.bot.tap.assert_called_once_with((1330, 715), verified_frame="selected")
        self.bot.tap.reset_mock()
        self.assertIsNone(self.driver.inspect_outfit("Balin"))
        self.bot.tap.assert_not_called()

    def simulate_heal(self, next_frame, occupancy=0.21, grain=218, seconds=54):
        self.scene("idle")
        self.driver.open = Mock(side_effect=lambda _: self.bot.last_im)

        def active(frame):
            if frame == "receipt":
                return {"units": 21, "remaining_seconds": 0}
            return None

        def draft(frame):
            if frame == "idle":
                return {"grain_cost": 0, "duration_seconds": 0}
            if frame == "draft":
                return {"grain_cost": grain, "duration_seconds": seconds}
            return None

        def read(frame, *box):
            if box == ROSTER_BOX:
                if frame == "idle":
                    return [(t.replace("1/1", "0/1").replace("16/16", "0/16").replace("4/4", "0/4"), x, y)
                            for t, x, y in HEAL_DRAFT]
                if frame == "draft":
                    return HEAL_DRAFT
                return HEAL_ACTIVE if frame == "receipt" else HEAL_ACTIVE[:6]
            if frame == "draft" and box == (570, 605, 1380, 779):
                return [("218/1.8m", 1085, 644)]
            return []

        def find(frame, text, box):
            if (frame, text) == ("idle", "^Select all$"):
                return (820, 740)
            if (frame, text) == ("draft", "^Treat$"):
                return (1130, 740)
            return None

        def tap(point, **kwargs):
            if point == (820, 740):
                self.scene("draft")
            else:
                self.assertEqual(point, (1130, 740))
                pending = read_object(self.path, {})["pending"]
                self.assertEqual(pending["native_treatment"], "all")
                self.assertEqual(pending["selection"], {})
                self.assertEqual(pending["spend"], {"grain": grain})
                self.scene(next_frame)

        self.reader.active_treatment.side_effect = active
        self.reader.treatment_draft.side_effect = draft
        self.reader.treatment_footer.side_effect = lambda frame: {
            "active": active(frame), "draft": draft(frame),
            "quote": (grain, 1_700_000) if frame == "draft" else None,
            "buttons": {"Select all": (820, 740), "Treat": (1130, 740)} if frame in ("idle", "draft") else {},
        }
        self.reader.apothecary_capacity.return_value = {"used": occupancy, "capacity": 200}
        self.reader.read.side_effect = read
        self.reader.find_text.side_effect = find
        self.bot.tap.side_effect = tap

    def test_positive_heal_receipt_with_zero_timer(self):
        self.simulate_heal("receipt")
        self.assertEqual(self.flow.step("heal", self.plan, "rev", self.driver, lambda: None), "maintenance verified")
        receipt = self.flow.data["receipts"][0]
        self.assertEqual(receipt["proof"]["remaining_seconds"], 0)
        self.assertFalse(receipt["proof"]["wallet_delta_verified"])
        self.assertEqual(receipt["proof"]["treatment_display_count"], 21)
        self.assertIsNone(receipt["proof"]["troop_count_verified"])
        self.assertEqual(self.flow.totals("fixture")["heal_jobs_unknown_headcount"], 1)
        self.assertEqual(self.flow.next_check("fixture", "rev", "heal", None)["at"], self.clock + 15)
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_treatment_footer_denominator_can_exceed_exact_selected_troops(self):
        self.simulate_heal("receipt")
        previous = self.reader.active_treatment.side_effect
        self.reader.active_treatment.side_effect = lambda frame: (
            {"units": 75, "displayed_numerator": 21, "remaining_seconds": 0}
            if frame == "receipt" else previous(frame))
        self.assertEqual(self.flow.step("heal", self.plan, "rev", self.driver, lambda: None),
                         "maintenance verified")
        self.assertEqual(self.flow.data["receipts"][0]["proof"]["treatment_display_count"], 21)

    def test_select_all_accepts_native_quote_without_reading_roster_rows(self):
        self.simulate_heal("receipt")
        footer = self.reader.treatment_footer.side_effect
        self.reader.treatment_footer.side_effect = lambda frame: footer(
            "draft" if frame == "quote without rows" else frame)
        self.bot.tap.side_effect = lambda *_, **__: self.scene("quote without rows")
        self.driver.read_treatment_rows = Mock(side_effect=AssertionError("native draft scanned the roster"))
        observed = self.driver.observe("heal", None)
        self.assertEqual((observed["native_treatment"], observed["heal_cost"]), ("all", {"grain": 218}))
        self.bot.tap.assert_called_once_with((820, 740), verified_frame="idle")
        self.bot.swipe.assert_not_called()

    def test_native_quote_11092_grain_4613_submits_without_reading_rounded_tallies(self):
        self.simulate_heal("receipt", occupancy=10.05, grain=11_092, seconds=46 * 60 + 13)
        self.plan["apothecary"]["max_resource_spend"]["grain"] = 12_000
        self.reader.apothecary_capacity.side_effect = AssertionError("unrequested occupancy gate")
        self.driver.read_treatment_rows = Mock(side_effect=AssertionError("unrequested roster tally"))
        self.assertEqual(self.flow.step("heal", self.plan, "rev", self.driver, lambda: None), "maintenance verified")
        receipt = self.flow.data["receipts"][0]
        self.assertEqual((receipt["spend"], receipt["duration_seconds"], receipt["units"]),
                         ({"grain": 11_092}, 2773, None))
        self.assertEqual(self.bot.tap.call_count, 2)
        self.bot.swipe.assert_not_called()

    def test_native_treat_requires_the_game_to_enable_the_button(self):
        self.simulate_heal("receipt")
        self.reader.treatment_action_enabled.return_value = False
        self.assertEqual(self.flow.step("heal", self.plan, "rev", self.driver, lambda: None),
                         "verified Treat action unavailable")
        self.assertIsNone(self.flow.pending)
        self.bot.tap.assert_called_once_with((820, 740), verified_frame="idle")

    def test_restricted_healing_selects_only_allowed_rows(self):
        self.simulate_heal("receipt")
        self.plan["apothecary"]["include"] = ["Herald"]
        initial_read = self.reader.read.side_effect
        only_herald = [(t.replace("1/1", "0/1").replace("4/4", "0/4"), x, y) for t, x, y in HEAL_DRAFT]
        self.reader.read.side_effect = lambda frame, *box: (
            only_herald if frame == "draft" and box == ROSTER_BOX else initial_read(frame, *box))
        self.bot.swipe.side_effect = lambda *args, **kwargs: self.scene("draft")
        with patch("maintenance_live.gold_slider_thumb", return_value=(853, 282)):
            observed = self.driver.observe("heal", None)
        self.assertEqual(observed["selection"], {"herald": 16})
        self.assertEqual(observed["wounded"], {"guard of the tower": 1, "herald": 16, "dunedain": 4})
        self.bot.swipe.assert_called_once()
        self.bot.tap.assert_not_called()

    def test_select_all_verifies_clipped_roster_across_overlapping_pages(self):
        self.simulate_heal("receipt")
        initial_read = self.reader.read.side_effect
        def rows(frame, *box):
            if box != ROSTER_BOX:
                return initial_read("draft" if frame == "draft tail" else frame, *box)
            if frame == "draft":
                return HEAL_DRAFT[:4]
            if frame == "draft tail":
                return HEAL_DRAFT[2:]
            return initial_read(frame, *box)

        initial_draft = self.reader.treatment_draft.side_effect
        self.reader.treatment_draft.side_effect = lambda frame: initial_draft(
            "draft" if frame == "draft tail" else frame)
        initial_footer = self.reader.treatment_footer.side_effect
        self.reader.treatment_footer.side_effect = lambda frame: initial_footer(
            "draft" if frame == "draft tail" else frame)
        initial_find = self.reader.find_text.side_effect
        self.reader.find_text.side_effect = lambda frame, label, box: (
            (250, 48) if label == "^Apothecary$" else initial_find(
                "draft" if frame == "draft tail" else frame, label, box))
        self.reader.read.side_effect = rows
        self.bot.swipe.side_effect = lambda *args, **kwargs: self.scene("draft tail")
        self.scene("draft")
        _, observed = self.driver.scan_treatment(
            "draft", draft=True, complete=lambda rows: sum(total for _, total in rows.values()) == 21)
        self.assertEqual(observed, {"guard of the tower": (1, 1), "herald": (16, 16), "dunedain": (4, 4)})
        self.bot.tap.assert_not_called()
        self.bot.swipe.assert_called_once()

    def test_heal_scan_reverses_once_at_repeated_bottom_and_does_not_double_count_knight(self):
        self.scene("middle")
        self.driver.title = Mock(return_value=True)
        guard = [("Treat wounded soldiers 2/2", 971, 136), ("III Guard of...", 668, 181)]
        shared = [("Treat wounded soldiers 48/48", 985, 247), ("III Guardian", 659, 293),
                  ("Treat wounded soldiers 49/49", 985, 359), ("III Herald", 644, 404)]
        end = [("Treat wounded soldiers 2/2", 971, 471), ("III Dúnedain", 660, 516)]
        knight = [("Treat wounded soldiers 9/9", 971, 543), ("IL Knight", 643, 583)]
        earlier = [("Treat wounded soldiers 9/9", 972, 100), ("Militia", 650, 146)]
        self.reader.read.side_effect = lambda frame, *box: {
            "middle": guard + shared + end,
            "bottom": shared + end + knight,
            "bounce": guard + shared + end + knight,
            "earlier": earlier + [(text, x, y + 75) for text, x, y in guard + shared + end],
        }[frame]
        screens = iter(("bottom", "bounce", "bottom", "earlier"))
        self.bot.swipe.side_effect = lambda *_, **kwargs: self.scene(next(screens))
        result = self.driver.scan_treatment("middle", draft=True,
                                             complete=lambda rows: sum(total for _, total in rows.values()) == 119)
        self.assertIsNotNone(result)
        self.assertEqual(result[1]["knight"], (9, 9))
        self.assertNotIn("l knight", result[1])
        self.assertEqual(self.bot.swipe.call_args.args, ((.54, .36), (.54, .64), 350))

    def test_heal_scan_refuses_a_second_name_at_the_same_scrolled_position(self):
        self.scene("draft")
        self.driver.title = Mock(return_value=True)
        first = HEAL_DRAFT + [("Treat wounded soldiers 9/9", 975, 473), ("Knight", 648, 518)]
        renamed = [(text.replace("Knight", "Knlght"), x, y - 20) for text, x, y in first]
        self.reader.read.side_effect = lambda frame, *box: first if frame == "draft" else renamed
        self.bot.swipe.side_effect = lambda *_, **kwargs: self.scene("renamed")
        result = self.driver.scan_treatment("draft", draft=True,
                                             complete=lambda rows: sum(total for _, total in rows.values()) == 39)
        self.assertIsNone(result)
        self.bot.swipe.assert_called_once()
        self.bot.tap.assert_not_called()

    def test_select_all_ignores_weighted_occupancy_disagreement(self):
        self.simulate_heal("receipt")
        self.plan["apothecary"]["max_resource_spend"]["grain"] = 3000
        self.scene("first page")
        self.reader.apothecary_capacity.return_value = {"used": 2.23, "capacity": 200}
        head = [("Treat wounded soldiers 9/9", 971, 137), ("III Guard of..", 667, 182)]
        common = [("Treat wounded soldiers 126/126", 997, 248), ("III Guardian", 659, 293),
                  ("Treat wounded soldiers 57/57", 985, 359), ("III Herald", 644, 404),
                  ("Treat wounded soldiers 13/13", 984, 471), ("III Dúnedain", 661, 516)]
        tail = [("Treat wounded soldiers 9/9", 972, 475), ("II Knight", 643, 520)]
        pages = {"first page": head + common,
                 "second page": [(text, x, y - 107) for text, x, y in common] + tail}
        draft = {"grain_cost": 2292, "duration_seconds": 573}
        self.reader.treatment_footer.side_effect = lambda frame: {
            "active": None, "draft": draft, "quote": (2292, 2_000_000),
            "buttons": {"Select all": (820, 740), "Treat": (1130, 740)},
        }
        self.reader.read.side_effect = lambda frame, *box: pages[frame] if box == ROSTER_BOX else []
        self.reader.find_text.side_effect = None
        self.reader.find_text.return_value = (250, 48)
        self.bot.tap.side_effect = None
        self.bot.swipe.side_effect = lambda *_, **kwargs: self.scene("second page")

        observed = self.driver.observe("heal", None)

        self.assertTrue(observed["ready"], observed)
        self.assertIsNone(self.driver.prepared[1]["units"])
        self.assertEqual(observed["heal_cost"], {"grain": 2292})
        self.bot.swipe.assert_not_called()

        self.reader.apothecary_capacity.return_value = {"used": 2.24, "capacity": 200}
        self.scene("first page")
        self.assertTrue(self.driver.observe("heal", None)["ready"])
        self.bot.swipe.assert_not_called()

    def test_affordable_healing_uses_exact_live_quotes_and_preserves_troop_rules(self):
        types = ("guard of the tower", "herald", "dunedain")
        wounded = (1, 16, 4)
        prices = (10, 10, 12)
        total_cost = lambda units: sum(count * price for count, price in zip(units, prices))
        for cap, allowed, broken_quote, expected, reason in (
            (100, (), None, {"guard of the tower": 1, "herald": 9}, "maintenance verified"),
            (9, (), None, None, "no verified affordable native treatment draft available"),
            (100, (), "calibration", {"guard of the tower": 1, "herald": 9}, "maintenance verified"),
            (100, (), "final", None, "no verified affordable native treatment draft available"),
            (50, ("Herald",), None, {"herald": 5}, "maintenance verified"),
            (0, (), None, None, "no grain available for treatment within the reserve and session limits"),
        ):
            with self.subTest(cap=cap, allowed=allowed, broken_quote=broken_quote):
                self.setUp()
                config = self.plan["apothecary"]
                config["max_resource_spend"]["grain"] = cap
                config["include"] = list(allowed)
                states = {}

                def show(units):
                    label = f"draft-{len(states)}"
                    states[label] = tuple(units)
                    self.scene(label)

                def footer(frame):
                    selected = states[frame]
                    grain = total_cost(selected)
                    buttons = {"Select all": (820, 740)}
                    if 0 < grain <= cap:
                        buttons["Treat"] = (1130, 740)
                    quoted = grain + 1 if broken_quote == "final" and selected == (1, 9, 0) else grain
                    return {"active": None, "draft": {"grain_cost": grain, "duration_seconds": grain // 4}
                            if grain else None, "quote": (quoted, 100_000) if grain else None, "buttons": buttons}

                def read(frame, *box):
                    if box != ROSTER_BOX:
                        return []
                    counts = iter(zip(states[frame], wounded))
                    return [(f"Treat wounded soldiers {selected}/{total}", x, y)
                            if text.startswith("Treat") else (text, x, y)
                            for text, x, y in HEAL_DRAFT
                            for selected, total in (next(counts) if text.startswith("Treat") else (0, 0),)]

                def drag(_, end, _duration, *, verified_frame):
                    self.assertEqual(verified_frame, self.bot.last_im)
                    x, y = end
                    index = (169, 282, 393).index(y)
                    counts = list(states[verified_frame])
                    counts[index] = round((x - 853) * wounded[index] / (1331 - 853))
                    show(counts)

                def tap(point, **kwargs):
                    if point == (820, 740):
                        show(wounded)
                    else:
                        self.assertIsNotNone(expected)
                        self.assertEqual(point, (1130, 740))
                        self.assertTrue(kwargs["mutation"])
                        self.assertEqual(self.flow.pending["selection"], expected if allowed else {})
                        self.assertEqual(total_cost(states[self.bot.last_im]), cap)

                show((0, 0, 0))
                self.reader.apothecary_capacity.return_value = {"used": .21, "capacity": 200}
                self.reader.treatment_footer.side_effect = footer
                self.reader.treatment_preview_grain.side_effect = (
                    AssertionError("empty draft calibration invoked") if broken_quote == "calibration"
                    else lambda frame: total_cost(states[frame]))
                self.reader.find_text.side_effect = lambda frame, label, box: (
                    (250, 48) if label == "^Apothecary$" else None)
                self.reader.read.side_effect = read
                self.bot.swipe.side_effect = drag
                self.bot.tap.side_effect = tap

                def verified_receipt(intent):
                    return self.driver.observation(
                        job={"id": "apothecary", "state": "busy", "job_id": "fixture",
                             "remaining_seconds": intent["duration_seconds"], "selection": expected,
                             "treatment_display_count": sum(expected.values())},
                        accepted_quote=True)

                with patch("maintenance_live.gold_slider_thumb", return_value=(900, 300)), patch.object(
                    self.driver, "heal_receipt", side_effect=verified_receipt,
                ):
                    outcome = self.flow.step("heal", self.plan, "rev", self.driver, lambda: None)

                self.assertEqual(outcome, reason)
                paid = [call for call in self.bot.tap.call_args_list if call.kwargs.get("mutation")]
                self.assertEqual(len(paid), int(expected is not None))
                if expected:
                    totals = self.flow.totals("fixture")
                    self.assertEqual(totals["heal_units"], sum(expected.values()) if allowed else 0)
                    self.assertEqual(totals["heal_jobs_unknown_headcount"], int(not allowed))
                    self.assertEqual(self.flow.totals("fixture")["heal_spend"], {"grain": cap})

    def test_partial_quantity_nudges_only_the_verified_plus_control(self):
        for increment, accepted in ((1, True), (2, False)):
            with self.subTest(increment=increment):
                self.setUp()
                before = "row-0"
                self.scene(before)
                quantities = {before: 0}
                self.reader.read.side_effect = lambda frame, *box: [
                    (f"Treat wounded soldiers {quantities[frame]}/1000", 970, 137),
                    ("Herald", 644, 182),
                ]

                def tap(point, *, verified_frame):
                    self.assertEqual(verified_frame, self.bot.last_im)
                    units = quantities[verified_frame] + increment
                    self.scene(f"row-{units}")
                    quantities[self.bot.last_im] = units

                self.bot.tap.side_effect = tap
                self.bot.swipe.side_effect = lambda *args, **kwargs: None
                geometry = {"herald": ((0, 1000), 137)}
                with patch("maintenance_live.gold_slider_thumb", return_value=(853, 169)), patch(
                    "maintenance_live.treatment_plus_button", return_value=(1363, 169),
                ):
                    result = self.driver.adjust_treatment_quantity(before, geometry, "herald", 3, 137)

                self.assertEqual(result, "row-3" if accepted else None)
                self.assertEqual(self.bot.tap.call_count, 3 if accepted else 1)

    def test_native_heal_does_not_gate_the_quote_on_occupancy_reread(self):
        self.simulate_heal("receipt")
        self.reader.apothecary_capacity.side_effect = lambda frame: {
            "used": 0.21 if frame == "idle" else 0.22, "capacity": 200,
        }

        observed = self.driver.observe("heal", None)

        self.assertTrue(observed["ready"])
        self.reader.apothecary_capacity.assert_not_called()
        self.bot.tap.assert_called_once_with((820, 740), verified_frame="idle")

    def test_zero_occupancy_defers_even_when_empty_message_is_covered(self):
        self.simulate_heal("receipt", occupancy=0)
        self.plan["apothecary"]["threshold_percent"] = 5
        reason = self.flow.step("heal", self.plan, "rev", self.driver, lambda: None)
        self.assertEqual(reason, "no wounded troops displayed")
        self.assertEqual(self.flow.next_check("fixture", "rev", "heal", None)["at"], self.clock + 180)
        self.bot.tap.assert_not_called()

    def test_select_all_refuses_a_disputed_native_quote(self):
        self.simulate_heal("receipt")
        original = self.reader.treatment_footer.side_effect

        def footer(frame):
            current = original(frame)
            if frame == "draft":
                current["draft"] = {"grain_cost": 219, "duration_seconds": 54}
            return current

        self.reader.treatment_footer.side_effect = footer
        self.assertEqual(self.flow.step("heal", self.plan, "rev", self.driver, lambda: None),
                         "native Select all quote unreadable")
        self.assertIsNone(self.flow.pending)
        self.bot.tap.assert_called_once_with((820, 740), verified_frame="idle")

    def test_ambiguous_heal_recovers_after_restart_without_resubmitting(self):
        self.simulate_heal("wrong receipt")
        reason = self.flow.step("heal", self.plan, "rev", self.driver, lambda: None)
        self.assertIn("no exact receipt", reason)
        restarted = self.journal()
        self.assertEqual(restarted.totals("fixture")["heal_units"], 0)
        self.assertIn("no exact receipt", restarted.reconcile(self.driver))
        self.scene("receipt")
        self.assertEqual(restarted.reconcile(self.driver), "maintenance verified")
        self.assertEqual(restarted.totals("fixture")["heal_spend"], {"grain": 218})
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_training_requires_matching_named_card_and_slot_countdown(self):
        self.plan["training"]["quantities"] = {"Guardians": 300}
        self.plan["training"]["include"] = ["Guardian"]
        self.scene("barracks idle")
        self.driver.open = Mock(return_value="barracks idle")

        def conscript(frame):
            self.driver.opened = "Conscript"
            result = "ready" if frame == "barracks idle" else "training"
            self.scene(result)
            return result

        def read(frame, *box):
            if frame in ("barracks idle", "barracks receipt"):
                amount = "5,482 +0/300" if frame == "barracks receipt" else "5,482"
                return [("Guardian", 347, 444), (amount, 391, 474)]
            if frame in ("ready", "training") and box == (95, 100, 1395, 573):
                return [("Reserves", 535, 392), ("5,482", 661, 391),
                        ("Reserves", 279, 221), ("2", 421, 221)]
            if frame == "training":
                return [("+0/300", 615, 340), ("00:06:55", 568, 359)]
            return []

        states = {"ready": IDLE, "draft": {**IDLE, "empty_draft": None, "draft": {
            "position": "upper_left", "quantity": 300, "duration_seconds": 404}},
            "training": {**IDLE, "running_slots": {"upper_right": ACTIVE_SLOT}}}
        self.reader.conscript_status.side_effect = lambda frame, **_: states.get(frame)
        self.reader.read.side_effect = read
        self.driver.open_conscript = Mock(side_effect=conscript)
        self.driver.title = Mock(side_effect=lambda frame, title: frame == "barracks receipt" and title == "Barracks")

        def select_batch(*args, stock):
            self.assertEqual(args, ("ready", "upper_left", (535, 392), 300))
            self.assertEqual(stock, STOCK)
            self.scene("draft")
            return "draft", states["draft"]["draft"]

        def tap(_, **kwargs):
            self.assertEqual(read_object(self.path, {})["pending"]["spend"], COSTS)
            self.scene("barracks receipt")

        self.driver.select_batch = Mock(side_effect=select_batch)
        self.bot.tap.side_effect = tap
        with (patch("maintenance_live.training_quote", return_value=(COSTS, RESERVES)),
              patch("maintenance_live.conscript_queue_troop", return_value="guardian"),
              patch.object(GameMaintenance, "gold_confirm", return_value=True)):
            reason = self.flow.step("training", self.plan, "rev", self.driver, lambda: None, subject="upper_left")
        self.assertIn("no exact receipt", reason)
        self.assertFalse(self.flow.data["receipts"])
        self.scene("barracks receipt")
        states["training"]["running_slots"] = {"upper_left": {"remaining_seconds": 415}}
        self.assertEqual(self.flow.reconcile(self.driver), "maintenance verified")
        self.assertEqual(self.flow.totals("fixture")["trained"], {"Guardians": 300})
        self.assertEqual(self.flow.next_check("fixture", "rev", "training", "upper_left")["at"], 515)
        self.bot.tap.assert_called_once()

    def test_training_calibrates_the_exact_batch_and_checks_its_quote(self):
        self.plan["training"].update(quantities={"Guardian": 50}, max_units=None,
                                     max_spend={"wood": 20000, "ore": 20000, "grain": 20000, "gold": 0})
        self.bot.d.w = 1920
        self.driver.point = pt
        self.driver.open = Mock(return_value="barracks")
        self.driver.find_training_card = Mock(return_value=("Guardian", {
            "position": (1040, 445), "stock": 4719, "training": None}))
        self.driver.open_conscript = Mock(return_value="clear")
        self.reader.read.return_value = [("Reserves", 1009, 456), ("4,719", 1136, 455)]
        anchor = (1009, 456)
        left_thumb, right_thumb = (.661354, .4806), (.792017, .4809)
        expected_cost = {"wood": 901, "ore": 1800, "grain": 2000}
        self.reader.conscript_status.side_effect = lambda frame, **_: {
            "clear": IDLE,
            "maximum": {**IDLE, "empty_draft": None, "draft": {
                "position": "upper_left", "quantity": 4900, "duration_seconds": 6416}},
            "target": {**IDLE, "empty_draft": None, "draft": {
                "position": slot, "quantity": 50, "duration_seconds": 65}},
        }[frame]

        def drag(start, end, ms, *, verified_frame):
            self.assertEqual(verified_frame, self.bot.last_im)
            self.assertEqual(start[1], end[1])
            if verified_frame == "clear":
                self.assertEqual(start, left_thumb)
                self.scene("maximum")
            else:
                self.assertEqual(start, right_thumb)
                self.assertEqual(int(end[0] * 1920), 1272)
                self.scene("target")

        transitions = []

        def wait_for(predicate, limit):
            accepted = predicate(self.bot.last_im)
            transitions.append(accepted)
            return self.bot.last_im if accepted else None

        self.bot.swipe.side_effect = drag
        self.bot.wait_for.side_effect = wait_for
        for slot in ("upper_right", "upper_left"):
            with self.subTest(slot=slot):
                self.scene("clear")
                self.bot.swipe.reset_mock()
                self.reader.conscript_status.reset_mock()
                transitions.clear()
                with (patch("maintenance_live.gold_slider_thumb", side_effect=(left_thumb, right_thumb)),
                      patch("maintenance_live.training_quote", return_value=(expected_cost, RESERVES)) as price,
                      patch("maintenance_live.conscript_queue_troop", return_value="guardian"),
                      patch.object(GameMaintenance, "gold_confirm", return_value=True)):
                    result = self.driver.observe_training("upper_left")
                self.assertEqual(self.bot.swipe.call_count, 2)
                self.assertEqual(transitions, [True, True])
                self.reader.conscript_status.assert_any_call("maximum", slider_anchor=anchor)
                self.bot.tap.assert_not_called()
                self.assertIsNone(self.flow.data["pending"])
                if slot == "upper_left":
                    self.assertEqual(result["preview"], {"troop": "Guardian", "quantity": 50, "spend": expected_cost})
                    self.assertEqual(self.driver.prepared[3], "target")
                    price.assert_called_once()
                    from maintenance_flow import proposal
                    totals = self.flow.totals("fixture")
                    self.assertEqual(proposal("training", self.plan, result, totals)["spend"], expected_cost)
                    self.assertIsNone(proposal("training", self.plan, result,
                                               {**totals, "training_spend": {"wood": 19100}}))
                else:
                    self.assertIn("could not be verified", result["reason"])
                    self.assertIsNone(self.driver.prepared)
                    price.assert_not_called()

    def test_training_requires_known_queue_order_and_reuses_busy_slot_timers(self):
        self.plan["training"]["queues"] = ["upper_left", "upper_right"]
        self.scene("conscript")
        self.driver.open = Mock(return_value="barracks")
        self.driver.find_training_card = Mock(return_value=("Guardian", {"position": (347, 444),
                                                                       "stock": STOCK, "training": None}))
        self.driver.open_conscript = Mock(return_value="conscript")
        self.driver.select_batch = Mock(return_value=None)
        self.reader.read.return_value = [("Reserves", 393, 456), ("5,482", 519, 455)]
        states = {**IDLE, "visible_slots": {**IDLE["visible_slots"], "upper_left": None}}
        self.reader.conscript_status.return_value = states
        reason = self.flow.step("training", self.plan, "rev", self.driver, lambda: None, subject="upper_right")
        self.assertIn("first verified idle queue is unreadable", reason)
        self.driver.select_batch.assert_not_called()

        states["running_slots"] = {"upper_left": ACTIVE_SLOT}
        self.driver.observe("training", "upper_right")
        self.driver.select_batch.assert_called_once_with("conscript", "upper_right", (393, 456), 300, stock=STOCK)

        states["running_slots"] = {"upper_left": ACTIVE_SLOT, "upper_right": {"remaining_seconds": 520},
                                   "lower_left": {"remaining_seconds": 620}}
        self.assertEqual(self.flow.step("training", self.plan, "rev", self.driver, lambda: None,
                                       subject="upper_left"), "verified job active")
        journal = self.journal()
        self.assertEqual(journal.next_check("fixture", "rev", "training", "upper_right")["at"], 620)
        self.assertEqual(journal.next_check("fixture", "rev", "training", "lower_left"), {})
        self.bot.tap.assert_not_called()

    def test_owned_speedup_requires_exact_item_decrement_and_timer(self):
        self.scene("active")
        self.driver.open = Mock(return_value="active")
        self.reader.active_treatment.return_value = {"units": 16373, "remaining_seconds": 16112}
        self.reader.apothecary_capacity.return_value = {"used": 195, "capacity": 200}

        def speedup(_):
            self.driver.opened = "Treatment Speed+"
            self.scene("before speedup")
            return "before speedup"

        state = {"before speedup": (16112, 135), "after speedup": (5293, 135)}

        def inventory(frame):
            remaining, owned = state[frame]
            return {"remaining_seconds": remaining, "visible_items": {ITEM: {"seconds": 10800, "owned": owned}}}

        def tap(_, **kwargs):
            self.assertEqual(read_object(self.path, {})["pending"]["item"], ITEM)
            self.clock += 19
            self.scene("after speedup")

        self.reader.read.return_value = [(ITEM, 745, 500), ("Use", 1100, 530)]
        self.reader.treatment_speed_inventory.side_effect = inventory
        self.bot.tap.side_effect = tap
        self.driver.open_speedup = speedup
        self.assertIn("no exact receipt", self.flow.step("owned_speedup", self.plan, "rev", self.driver, lambda: None))
        state["after speedup"] = (9000, 134)
        self.assertIn("no exact receipt", self.flow.reconcile(self.driver))
        state["after speedup"] = (5293, 134)
        restarted = self.journal()
        restarted_driver = GameMaintenance(self.bot, lambda x, y: (x, y), (40, 50))
        restarted_driver.title = Mock(side_effect=lambda frame, title: frame == "active" and title == "Apothecary")
        self.reader.treatment_speed_inventory.side_effect = lambda frame: inventory(frame) if frame in state else None

        def reopen(frame):
            self.assertEqual(frame, "active")
            restarted_driver.opened = "Treatment Speed+"
            self.scene("after speedup")
            return "after speedup"

        def close(point):
            self.assertEqual(point, (1217 / 1280, 91 / 720))
            self.scene("active")

        restarted_driver.open_speedup = reopen
        self.bot.tap.side_effect = close
        self.assertEqual(restarted.reconcile(restarted_driver), "maintenance verified")
        self.assertEqual(restarted.totals("fixture")["speedups"], 1)
        self.assertEqual(restarted.next_check("fixture", "rev", "heal", None)["at"], 119 + 5293)
        self.assertEqual(self.bot.tap.call_count, 2)

    def test_number_formats_do_not_turn_rounded_costs_into_exact_spend(self):
        self.assertEqual(balance_floor("1.8m"), 1_700_000)
        self.assertEqual(quote("1,742/1.9m"), (1742, 1_800_000))
        self.assertIsNone(quote("215.0k/2.0m"))
        self.assertFalse(training_progress([("+999/300", 0, 0)], 300))
        self.assertFalse(training_progress([("+0/300", 0, 0), ("+0/301", 0, 0)], 300))
        self.assertTrue(training_progress([("+0/300", 0, 0)], 300))


class CapturedMaintenanceEntry(unittest.TestCase):
    @unittest.skipUnless(os.getenv("RTW_MAINTENANCE_MAP_ARCHIVE") and os.getenv("RTW_MAINTENANCE_FIXTURES"),
                         "saved maintenance map and settlement were not supplied")
    def test_native_map_uses_owned_entry_without_local_heading_probes(self):
        with ZipFile(os.environ["RTW_MAINTENANCE_MAP_ARCHIVE"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            row = manifest["frames"][-1]
            raw = np.frombuffer(archive.read(row["file"]), np.uint8)
        overworld = recognition_frame(cv2.imdecode(raw, cv2.IMREAD_COLOR), 1920)
        city = cv2.imread(str(Path(os.environ["RTW_MAINTENANCE_FIXTURES"]) / "settlement.png"))
        reader = Reader(inference_threads=2, fast_scene=True)
        bot = Mock(r=reader, last_im=overworld, frame_current=True)
        bot.is_current_frame.side_effect = lambda image: image is bot.last_im
        driver = GameMaintenance(bot, pt, (0, 0), home=("Fixture owner", (1, 2)))
        building_pt = reader.find_text(city, "^Apothecary$", (750, 155, 1160, 250))
        self.assertIsNotNone(building_pt)

        def enter(frame, ready):
            self.assertIs(frame, overworld)
            bot.tap.assert_not_called()
            self.assertEqual(ready(city), building_pt)
            bot.last_im = city
            return city

        driver.enter_settlement = Mock(side_effect=enter)
        driver.title = Mock(side_effect=AssertionError("No local title probe needed from the verified map"))
        bot.wait_for.return_value = "apothecary"
        self.assertEqual(driver.open("Apothecary"), "apothecary")
        driver.enter_settlement.assert_called_once()
        self.assertTrue(driver.enter_settlement.call_args.args[0] is overworld)
        self.assertEqual(bot.tap.call_args.args[0], pt(building_pt[0], building_pt[1] - 75))
        self.assertIs(bot.tap.call_args.kwargs["verified_frame"], city)
        driver.title.assert_not_called()


class CapturedGuardianCalibration(unittest.TestCase):
    @unittest.skipUnless(os.getenv("RTW_SHIFTED_TRAINING_ARCHIVE"), "shifted Conscript sequence was not supplied")
    def test_shifted_training_rail_can_move_below_its_old_floor(self):
        reader = Reader(inference_threads=2, shared_order_ocr=True)
        with ZipFile(os.environ["RTW_SHIFTED_TRAINING_ARCHIVE"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            maximum, shorter, incorrect = [
                recognition_frame(cv2.imdecode(np.frombuffer(archive.read(row["file"]), np.uint8),
                                               cv2.IMREAD_COLOR), 1920)
                for row in manifest["frames"]
            ]
        swipes = [row for row in manifest["inputs"] if row["operation"] == "swipe"]
        empty_thumb = tuple(swipes[-3]["position"][0])
        anchor = (1049.35, 469.6)
        unreadable_50 = object()
        clear = object()
        native_status = reader.conscript_status

        def status(frame, **kwargs):
            if frame is clear:
                return IDLE
            if frame is unreadable_50:
                return None
            return native_status(frame, **kwargs)

        reader.conscript_status = status
        bot = Mock(r=reader, d=Mock(w=3840), frame_current=True, last_im=clear, last_frame_at=100)
        bot.plan = validate_plan({"session_id": "fixture", "training": {"enabled": True, "queues": ["upper_left"],
                                  "quantities": {"Guardian": 50}, "max_spend": COSTS}})
        bot.maintenance.totals.return_value = {"trained": {}}
        bot.now.return_value = 100
        driver = GameMaintenance(bot, pt, (0, 0))
        reserve = driver.training_reserve_anchor
        self.assertTrue(all(not action["mutation"] for action in manifest["inputs"]))
        self.assertEqual([status(frame, slider_anchor=anchor)["draft"]["quantity"]
                          for frame in (maximum, shorter, incorrect)], [5000, 850, 800])
        driver.open = Mock(return_value=clear)
        driver.find_training_card = Mock(return_value=("Guardian", {
            "position": anchor, "stock": 1979, "training": None}))
        driver.open_conscript = Mock(return_value=clear)
        driver.training_reserve_anchor = lambda im, position, stock: (
            anchor if im is clear else reserve(im, position, stock))

        def thumb(frame, *geometry):
            return empty_thumb if frame is clear else gold_slider_thumb(frame, *geometry)

        def swipe(start, end, duration, *, verified_frame):
            self.assertIs(verified_frame, bot.last_im)
            if verified_frame is clear:
                bot.last_im = maximum
            elif verified_frame is maximum:
                self.assertAlmostEqual(end[0], swipes[-2]["position"][1][0], places=3)
                bot.last_im = shorter
            else:
                self.assertIs(verified_frame, shorter)
                self.assertTrue(.661 < end[0] < .666, f"proposed slider coordinate {end[0]}")
                bot.last_im = unreadable_50

        bot.swipe.side_effect = swipe
        bot.wait_for.side_effect = lambda predicate, limit: bot.last_im if predicate(bot.last_im) else None
        with patch("maintenance_live.gold_slider_thumb", side_effect=thumb):
            result = driver.observe_training("upper_left")
        self.assertIn("could not be verified", result["reason"])
        self.assertEqual(bot.swipe.call_count, 3)
        self.assertIsNone(driver.prepared)
        bot.tap.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_NATIVE_CONSCRIPT_ARCHIVE"), "saved native Conscript sequence was not supplied")
    def test_native_guardian_refusal_replays_through_guarded_training(self):
        with ZipFile(os.environ["RTW_NATIVE_CONSCRIPT_ARCHIVE"]) as archive:
            frames = [cv2.imdecode(np.frombuffer(archive.read(name), dtype=np.uint8), cv2.IMREAD_COLOR)
                      for name in sorted(archive.namelist()) if name.endswith(".png")]
        self.assertEqual([frame.shape for frame in frames], [(2160, 3840, 3)] * 3)
        clear, maximum, exact = (recognition_frame(frame, 1920) for frame in frames)
        reader = Reader(inference_threads=2, shared_order_ocr=True)
        costs = {"wood": 900, "ore": 1800, "grain": 2000}

        def read_quote(frame, tokens=None):
            if tokens is None:
                tokens = reader.read(frame, 510, 631, 1225, 776)
            return training_quote(tokens, frame, pt, read_line=reader.read_fixed_line)

        self.assertIsNone(read_quote(clear))
        self.assertIsNone(read_quote(maximum))
        self.assertEqual(read_quote(exact), (costs, {"wood": 2_100_000, "ore": 2_100_000, "grain": 2_000_000}))

        def icon(frame, resource):
            x, y = TRAINING_COSTS[resource][1]
            left, top = pt(x - 14, y - 14)
            right, bottom = pt(x + 14, y + 14)
            h, w = frame.shape[:2]
            return frame[round(top * h):round(bottom * h), round(left * w):round(right * w)]

        tokens = reader.read(exact, 510, 631, 1225, 776)
        for first, second in (("wood", "ore"), ("grain", "wood"), ("ore", "gold")):
            with self.subTest(swapped=(first, second)):
                exchanged = exact.copy()
                for destination, source in ((first, second), (second, first)):
                    target = icon(exchanged, destination)
                    target[:] = cv2.resize(icon(exact, source), target.shape[1::-1], interpolation=cv2.INTER_AREA)
                self.assertIsNone(read_quote(exchanged, tokens))
        nonzero_gold = [("1/117.7k" if 729 <= y <= 770 and "/" in text else text, x, y) for text, x, y in tokens]
        self.assertIsNone(read_quote(exact, nonzero_gold))

        with TemporaryDirectory() as directory:
            plan = validate_plan({"session_id": "fixture", "training": {"enabled": True, "queues": ["upper_left"],
                                  "quantities": {"Guardian": 50}, "max_units": 50, "max_spend": costs}})
            path = Path(directory) / "receipts.json"
            flow = MaintenanceFlow(path, BINDING, lambda: 100)
            bot = Mock(r=reader, d=Mock(w=3840), plan=plan, maintenance=flow, frame_current=True,
                       last_frame_at=100, last_im=clear)
            bot.now.return_value = 100
            driver = GameMaintenance(bot, pt, (0, 0))
            driver.open = Mock(return_value="barracks")
            driver.find_training_card = Mock(return_value=("Guardian", {
                "position": (1040, 445), "stock": 4719, "training": None}))
            driver.open_conscript = Mock(return_value=clear)
            driver.observe_receipt = Mock(return_value=None)
            bot.wait_for.side_effect = lambda predicate, limit: bot.last_im if predicate(bot.last_im) else None

            def swipe(start, end, duration, *, verified_frame):
                self.assertIs(verified_frame, bot.last_im)
                bot.last_im = maximum if verified_frame is clear else exact

            def confirm(position, *, mutation, verified_frame):
                self.assertTrue(mutation)
                self.assertIs(verified_frame, exact)
                pending = read_object(path, {})["pending"]
                self.assertEqual((pending["troop"], pending["quantity"], pending["queue_id"], pending["spend"]),
                                 ("Guardian", 50, "upper_left", costs))

            bot.swipe.side_effect = swipe
            bot.tap.side_effect = confirm
            result = flow.step("training", plan, "revision", driver, lambda: None, subject="upper_left")
            self.assertIn("no exact receipt", result)
            self.assertEqual(bot.swipe.call_count, 2)
            self.assertEqual(bot.tap.call_count, 1)
            self.assertEqual(flow.totals("fixture")["trained"], {})

    @unittest.skipUnless(os.getenv("RTW_GUARDIAN_TRAINING_FIXTURES"), "saved Guardian slider draft was not supplied")
    def test_saved_guardian_maximum_keeps_queue_duration_and_selected_slider_bound(self):
        root = Path(os.environ["RTW_GUARDIAN_TRAINING_FIXTURES"])
        reader = Reader(inference_threads=2)
        anchor = (1009, 456)
        for number in (5, 6, 7, 8):
            with self.subTest(frame=number):
                archived = cv2.imread(str(root / f"frame-{number:02d}.jpg"))
                self.assertIsNotNone(archived)
                frame = recognition_frame(archived, 1920)
                actual = reader.conscript_status(frame, slider_anchor=anchor)
                if number == 5:
                    self.assertTrue(actual["empty_draft"])
                    self.assertIsNone(actual["draft"])
                else:
                    self.assertEqual(actual["draft"], {"position": "upper_left", "quantity": 4900,
                                                       "duration_seconds": 6416})
                    self.assertIsNone(reader.conscript_status(frame, slider_anchor=(550, 456))["draft"])
                    self.assertIsNone(training_quote(reader.read(frame, 510, 631, 1225, 776), frame, pt))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_new_guardian_quote_keeps_exact_resources_and_rejects_a_wrong_icon(self):
        from zipfile import ZipFile

        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(root / "shire-overnight-6978724/barracks-exit-0559/training-refused.zip") as evidence:
            manifest = json.loads(evidence.read("manifest.json"))
            raw = np.frombuffer(evidence.read(manifest["frames"][-1]["file"]), np.uint8)
        frame = recognition_frame(cv2.imdecode(raw, cv2.IMREAD_COLOR), 1920)
        reader = Reader(inference_threads=2)
        tokens = reader.read(frame, 510, 631, 1225, 776)
        self.assertTrue(GameMaintenance.gold_confirm(frame))
        self.assertEqual(conscript_queue_troop(frame, "upper_left"), "guardian")
        self.assertEqual(training_quote(tokens, frame, pt, read_line=reader.read_fixed_line), (
            {"wood": 900, "ore": 1_800, "grain": 2_000}, {"wood": 2_300_000, "ore": 2_400_000, "grain": 2_200_000},
        ))
        exchanged = frame.copy()
        left, top = pt(566 - 14, 698 - 14)
        right, bottom = pt(566 + 14, 698 + 14)
        height, width = frame.shape[:2]
        exchanged[round(top * height):round(bottom * height), round(left * width):round(right * width)] = 0
        self.assertIsNone(training_quote(tokens, exchanged, pt, read_line=reader.read_fixed_line))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_active_training_progress_with_joined_hourglass_needs_a_matching_queue_portrait(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(root / "shire-overnight-fbc2818/training-0641/training-refused.zip") as evidence:
            manifest = json.loads(evidence.read("manifest.json"))
            row = manifest["frames"][-1]
            raw = np.frombuffer(evidence.read(row["file"]), np.uint8)
        frame = recognition_frame(cv2.imdecode(raw, cv2.IMREAD_COLOR), 1920)
        reader = Reader(inference_threads=2)
        bot = Mock(r=reader, last_im=frame, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        intent = {"at": 96.0, "queue_id": "upper_left", "troop": "Guardian", "quantity": 50,
                  "training_position": [1018, 445], "training_stock_before": 2029}
        observed = driver.conscript_receipt(frame, intent)
        self.assertTrue(observed["accepted_quote"])
        self.assertEqual(observed["job"]["remaining_seconds"], 59)
        for portrait in (None, "herald"):
            with patch("maintenance_live.conscript_queue_troop", return_value=portrait):
                self.assertIsNone(driver.conscript_receipt(frame, intent))
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "quantity": 51}))
        bot.tap.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_active_guardian_receipt_uses_exact_progress_from_the_same_visible_roster(self):
        from zipfile import ZipFile

        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(root / "shire-overnight-f8b1db1/training-0609/training-refused.zip") as evidence:
            manifest = json.loads(evidence.read("manifest.json"))
            row = manifest["frames"][-1]
            raw = np.frombuffer(evidence.read(row["file"]), np.uint8)
        frame = recognition_frame(cv2.imdecode(raw, cv2.IMREAD_COLOR), 1920)
        reader = Reader(inference_threads=2)
        bot = Mock(r=reader, last_im=frame, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        intent = {"at": 96.0, "queue_id": "upper_left", "troop": "Guardian", "quantity": 50,
                  "training_position": [1018, 445], "training_stock_before": 1879}
        expected = {"id": "upper_left", "state": "busy", "remaining_seconds": 61,
                    "job_id": "upper_left:96.000000", "troop": "Guardian", "quantity": 50}
        self.assertEqual(driver.conscript_receipt(frame, intent)["job"], expected)
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "queue_id": "upper_right"}))
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "quantity": 51}))
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "training_stock_before": 6336}))
        bot.tap.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_GUARDIAN_EXACT_FIXTURES") and os.getenv("RTW_MAINTENANCE_FIXTURES"),
                         "saved exact Guardian draft and named comparison portraits were not supplied")
    def test_exact_guardian_quote_refuses_a_same_stock_herald_and_accepts_the_matching_receipt(self):
        root = Path(os.environ["RTW_GUARDIAN_EXACT_FIXTURES"])
        frames = [cv2.imread(str(root / f"frame-{n:02d}.jpg")) for n in (6, 7, 8, 9)]
        self.assertTrue(all(frame is not None for frame in frames))
        clear, maximum, guardian, second_quote = (recognition_frame(frame, 1920) for frame in frames)
        herald_portrait = cv2.imread(str(Path(os.environ["RTW_MAINTENANCE_FIXTURES"]) / "heal_second.png"))
        self.assertIsNotNone(herald_portrait)
        herald = guardian.copy()
        # Substitute the independently labelled Herald portrait without changing any OCR or queue evidence.
        h, w = herald.shape[:2]
        portrait = herald[round(588 * h / 720):round(622 * h / 720),
                          round(50 * w / 1280):round(87 * w / 1280)]
        portrait[:] = cv2.resize(herald_portrait[170:230, 584:635], (portrait.shape[1], portrait.shape[0]),
                                 interpolation=cv2.INTER_AREA)
        actual = Reader(inference_threads=2)
        self.assertEqual(conscript_queue_troop(guardian, "upper_left"), "guardian")
        self.assertEqual(conscript_queue_troop(second_quote, "upper_left"), "guardian")
        self.assertIsNone(conscript_queue_troop(herald, "upper_left"))
        tokens = actual.read(second_quote, 510, 631, 1225, 776)
        self.assertEqual(training_quote(tokens, second_quote, pt, read_line=actual.read_fixed_line)[0],
                         {"wood": 900, "ore": 1800, "grain": 2000})
        malformed_ore = [("1.800/2.1m" if 795 <= x <= 920 and 677 <= y <= 720 else text, x, y)
                         for text, x, y in tokens]
        self.assertEqual(training_quote(malformed_ore, second_quote, pt, read_line=Mock(return_value="1,800/2.1m"))[0],
                         {"wood": 900, "ore": 1800, "grain": 2000})
        self.assertIsNone(training_quote(malformed_ore, second_quote, pt, read_line=Mock(return_value="1,800/21m")))
        self.assertIsNone(training_quote([*tokens, ("1.801/2.1m", 861, 698)], second_quote, pt,
                                         read_line=actual.read_fixed_line))
        wrong_icons = second_quote.copy()
        wood = second_quote[298:314, 239:255]
        ore = second_quote[298:314, 337:353]
        wrong_icons[298:314, 239:255] = ore
        wrong_icons[298:314, 337:353] = wood
        self.assertIsNone(training_quote(tokens, wrong_icons, pt, read_line=actual.read_fixed_line))
        for candidate in (herald, guardian):
            with self.subTest(guardian=candidate is guardian), TemporaryDirectory() as directory:
                plan = validate_plan({"session_id": "fixture", "training": {"enabled": True, "queues": ["upper_left"],
                                      "quantities": {"Guardian": 50}, "max_units": 50,
                                      "max_spend": {"wood": 900, "ore": 1800, "grain": 2000}}})
                flow = MaintenanceFlow(Path(directory) / "maintenance_receipts.json", BINDING, lambda: 100)
                reader = Mock(wraps=actual)
                bot = Mock(r=reader, d=Mock(w=1920), plan=plan, maintenance=flow, frame_current=True, last_frame_at=100)
                bot.now.return_value = 100
                bot.wait_for.side_effect = lambda predicate, limit: bot.last_im if predicate(bot.last_im) else None
                driver = GameMaintenance(bot, pt, (0, 0))
                driver.open = Mock(return_value="barracks")
                driver.find_training_card = Mock(return_value=("Guardian", {
                    "position": (1040, 445), "stock": 4719, "training": None}))

                def open_conscript(frame):
                    driver.opened = "Conscript"
                    bot.last_im = "running" if isinstance(frame, str) and frame == "receipt" else clear
                    return bot.last_im

                def status(frame, **kwargs):
                    if isinstance(frame, str) and frame == "running":
                        return {**IDLE, "running_slots": {"upper_left": {"remaining_seconds": 62}}}
                    return actual.conscript_status(frame, **kwargs)

                def read(frame, *box):
                    if isinstance(frame, str):
                        if frame == "receipt":
                            return [("Guardian", 1040, 445), ("4,719 +0/50", 1070, 475)]
                        if box == (95, 100, 1395, 573):
                            return [("Reserves", 991, 456), ("4,719", 1101, 456)]
                        return [("+0/50", 1000, 390), ("00:01:02", 1050, 414)]
                    return actual.read(frame, *box)

                driver.open_conscript = Mock(side_effect=open_conscript)
                driver.title = Mock(side_effect=lambda frame, title: isinstance(frame, str) and frame == "receipt" and title == "Barracks")
                reader.conscript_status.side_effect = status
                reader.read.side_effect = read
                bot.swipe.side_effect = lambda *args, verified_frame: setattr(
                    bot, "last_im", maximum if verified_frame is clear else candidate)
                bot.tap.side_effect = lambda *args, **kwargs: setattr(bot, "last_im", "receipt")
                result = flow.step("training", plan, "revision", driver, lambda: None, subject="upper_left")
                if candidate is guardian:
                    self.assertEqual(result, "maintenance verified")
                    self.assertEqual(flow.totals("fixture")["trained"], {"Guardian": 50})
                    self.assertEqual(bot.tap.call_count, 1)
                    self.assertIs(bot.tap.call_args.kwargs["verified_frame"], guardian)
                else:
                    self.assertIn("queue portrait could not verify Guardian", result)
                    self.assertEqual(flow.totals("fixture")["trained"], {})
                    bot.tap.assert_not_called()
                self.assertEqual(bot.swipe.call_count, 2)


@unittest.skipUnless(os.getenv("RTW_MAINTENANCE_FIXTURES"), "saved maintenance frames were not supplied")
class CapturedScreens(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reader = Reader(inference_threads=2)

    def frame(self, name):
        frame = cv2.imread(str(Path(os.environ["RTW_MAINTENANCE_FIXTURES"]) / (name + ".png")))
        self.assertIsNotNone(frame, name)
        return frame

    def test_real_outfit_gauge_and_current_catalog_costs(self):
        result = self.reader.outfit_reserve_status(self.frame("dain"))
        self.assertEqual(result["commander"], "Dáin Ironfoot")
        self.assertEqual(result["command"], {"used": 55, "capacity": 66})
        self.assertEqual(result["command_capacity_hundredths"], 6600)
        self.assertEqual(result["visible_reserves"], {"Eagles": 2, "Guardian": 5482, "Herald": 2039,
                                                       "Guard of the Tower": 8704, "Dúnedain": 16024})
        self.assertEqual(result["command_cost_hundredths"]["Eagles"], 20)
        self.assertEqual(result["command_cost_hundredths"]["Guardian"], 1)
        self.assertFalse(result["complete_roster"])

    def test_real_outfit_proposes_only_visible_reserves_allowed_by_the_policy(self):
        frame = self.frame("dain")
        plan = validate_plan({"session_id": "survey", "troops": {"commanders": {"Dáin Ironfoot": {
            "include": ["Dunedain", "Guardians", "Guard of the Tower"], "exclude": ["Eagles"],
            "reserves": {"Guardian": 1000, "Herald": 2039}, "auto_fill": True}}}})
        bot = Mock(r=self.reader, last_im=frame, frame_current=True, last_frame_at=100, plan=plan)
        driver = GameMaintenance(bot, pt, pt(80, 55))
        result = driver.survey_outfit("Dáin Ironfoot")
        self.assertEqual(result["visible_reserve_candidates"],
                         {"Guardian": 4482, "Guard of the Tower": 8704, "Dúnedain": 16024})
        self.assertEqual(result["required_reserves_unobserved"], [])
        self.assertEqual(result["positioned_labels"], ["Guardian"])
        self.assertIsNone(result["draft_allocation"])
        bot.tap.assert_not_called()
        bot.retain_decision_evidence.assert_called_once_with(
            "outfit-survey", "verified named Outfit reserve observation", current_only=True, commander="Dáin Ironfoot")

    def test_saved_native_refill_control_prompt_and_selected_counts(self):
        army, prompt, after = map(self.frame, ("army_panel", "refill_draft", "refill_after"))
        button = self.reader.army_refill_control(army)
        self.assertIsNotNone(button)
        self.assertAlmostEqual(button[0], 1350, delta=12)
        self.assertAlmostEqual(button[1], 600, delta=12)
        self.assertIsNone(self.reader.army_refill_control(prompt))
        self.assertEqual(set(self.reader.army_auto_confirmation(prompt, controls=True)), {"OK", "Cancel"})
        self.assertEqual(self.reader.army_refill_state(army, "Isildur")["troop_count"], 7190)
        self.assertEqual(self.reader.army_refill_state(after, "Dáin Ironfoot")["troop_count"], 6600)
        self.assertIsNone(self.reader.army_refill_state(after, "Isildur"))

    def test_named_army_can_be_read_when_auto_is_unavailable(self):
        army, prompt, outfit = map(self.frame, ("army_panel", "refill_draft", "dain"))
        x, y = self.reader.army_refill_control(army)
        dimmed = army.copy()
        h, w = dimmed.shape[:2]
        a, b = pt(x - 26, y - 28)
        c, d = pt(x + 26, y + 28)
        area = dimmed[round(b * h):round(d * h), round(a * w):round(c * w)]
        area[:] = cv2.cvtColor(cv2.cvtColor(area, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        self.assertIsNone(self.reader.army_refill_control(dimmed))
        self.assertEqual(self.reader.army_refill_state(dimmed, "Isildur"),
                         self.reader.army_refill_state(army, "Isildur"))
        self.assertIsNone(self.reader.army_refill_state(dimmed, "Balin"))
        self.assertIsNone(self.reader.army_refill_state(prompt, "D\u00e1in Ironfoot"))
        self.assertIsNone(self.reader.army_refill_state(outfit, "D\u00e1in Ironfoot"))

        bot = Mock(r=self.reader, last_im=dimmed, frame_current=True, last_frame_at=100)
        bot.now.return_value = 100
        bot.plan = validate_plan({"session_id": "fixture", "selection": {"include": ["Isildur"]}})
        driver = GameMaintenance(bot, pt, (0, 0))
        driver.select_refill_army = Mock(return_value=dimmed)
        driver.open_selected_outfit = Mock()
        observation = driver.observe_native_refill("Isildur")
        self.assertEqual(observation["reason"], "army already at full command")
        self.assertEqual(observation["troop_count"], 7190)
        driver.refill_read = None
        with patch.object(self.reader, "army_command_gauge", return_value={"used": 72, "capacity": 73}):
            observation = driver.observe_native_refill("Isildur")
        self.assertIn("Auto unavailable; needs exact Outfit", observation["reason"])
        self.assertIsNone(driver.prepared)
        driver.open_selected_outfit.assert_not_called()
        bot.tap.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_REFILL_FAILURE_CAPTURE"), "saved scroll-end Army screen was not supplied")
    def test_saved_refill_timeout_reads_selected_army_outside_the_visible_roster(self):
        with ZipFile(os.environ["RTW_REFILL_FAILURE_CAPTURE"]) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            raw = archive.read(manifest["frames"][-1]["file"])
        frame = recognition_frame(cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR), 1920)
        self.assertNotIn("Balin", {row["name"] for row in self.reader.armies(frame)})
        self.assertEqual(self.reader.army_refill_state(frame, "Balin"), {
            "commander": "Balin", "capacity": 71, "command_used": 71, "troop_count": 7040,
            "formations": 1, "in_town": True,
        })
        self.assertIsNone(self.reader.army_refill_state(frame, "Isildur"))

    def test_real_levy_entry_and_known_return_are_observed_without_taps(self):
        bot = Mock(r=self.reader, last_im=self.frame("settlement"), frame_current=True, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        self.assertEqual(driver.inspect_levy()["panel"], "gold_levy_entry")
        state = driver.levy_entry_state(bot.last_im)
        self.assertEqual(state["claims_remaining"], 5)
        self.assertGreater(state["gems_owned"], 0)
        self.assertRegex(state["gold_display"], r"\d+(?:\.\d+)?[KkMm]")
        self.assertAlmostEqual(state["entry"][0], .28, places=2)
        self.assertAlmostEqual(state["entry"][1], .51, places=2)
        bot.tap.assert_not_called()
        evidence = os.getenv("RTW_HEAL_REPLAY_ROOT")
        if not evidence:
            return
        root = Path(evidence)
        bot.search_scene.return_value = "map"
        for relative, commander, origin, timer in (
            ("shire-limit-qualification-1-resume-4/dain-return-observation.jpg", "Dáin Ironfoot", [565, 942], 105),
            ("shire-fresh-completion-1/gandalf-white-return.jpg", "Gandalf the White", [579, 927], 71),
        ):
            with self.subTest(commander=commander):
                bot.last_im = cv2.imread(str(root / relative))
                self.assertIsNotNone(bot.last_im)
                portrait = None
                if commander == "Gandalf the White":
                    y, _ = self.reader.march_shortcut_countdowns(bot.last_im)[0]
                    portrait = self.reader.march_shortcut_portrait(bot.last_im, y)
                result = driver.inspect_recall(commander, {"origin": origin, "destination": [566, 930]}, portrait)
                self.assertEqual(result["remaining_seconds"], timer)
                bot.tap.assert_not_called()

    def test_training_draft_icons_and_active_slot(self):
        image = self.frame("train_draft")
        tokens = self.reader.read(image, 510, 631, 1225, 776)
        self.assertEqual(training_quote(tokens, image, pt)[0], COSTS)
        self.assertTrue(GameMaintenance.gold_confirm(image))
        self.assertIsNotNone(gold_slider_thumb(image, pt, 348, 530, 410))
        exchanged = image.copy()
        wood, ore = image[596:627, 478:510], image[596:627, 674:706]
        exchanged[596:627, 478:510] = ore
        exchanged[596:627, 674:706] = wood
        self.assertIsNone(training_quote(tokens, exchanged, pt))
        self.assertEqual(self.reader.conscript_status(image)["draft"]["quantity"], 300)
        self.assertEqual(conscript_queue_troop(image, "upper_left"), "guardian")
        barracks = self.frame("train_after")
        card = barracks_card(self.reader.read(barracks, 55, 110, 1405, 615), "Guardian")
        self.assertEqual((card["stock"], card["training"]), (5482, 300))
        self.assertGreater(barracks_scroll_position(barracks), barracks_scroll_position(self.frame("barracks")))
        timer = self.frame("train_timer")
        self.assertEqual(self.reader.conscript_status(timer)["running_slots"], {"upper_left": ACTIVE_SLOT})
        self.assertEqual(conscript_queue_troop(timer, "upper_left"), "guardian")

    def test_saved_training_submit_is_verified_on_the_existing_conscript_screen(self):
        archive = os.getenv("RTW_TRAIN_RECEIPT_REPLAY")
        if not archive:
            self.skipTest("saved Conscript submission was not supplied")
        with ZipFile(archive) as replay:
            manifest = json.loads(replay.read("manifest.json"))
            intent = manifest["decision"]["pending"]
            record = manifest["frames"][0]
            raw = cv2.imdecode(np.frombuffer(replay.read(record["file"]), dtype=np.uint8), cv2.IMREAD_COLOR)
        frame = recognition_frame(raw, record["recognition_shape"][1])
        bot = Mock(r=self.reader, last_im=frame, last_frame_at=record["at"], frame_current=True)
        bot.wait_for.side_effect = AssertionError("verified receipt should not reopen Barracks")
        driver = GameMaintenance(bot, pt, (0, 0))
        driver.opened = "Conscript"

        observed = driver.training_receipt(intent)

        self.assertTrue(observed["accepted_quote"])
        self.assertEqual((observed["job"]["id"], observed["job"]["troop"], observed["job"]["quantity"],
                          observed["job"]["remaining_seconds"]), ("upper_left", "Guardian", 50, 63))
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "queue_id": "upper_right"}))
        self.assertIsNone(driver.conscript_receipt(frame, {**intent, "quantity": 100}))
        bot.tap.assert_not_called()

    def test_active_guardian_does_not_block_allowed_idle_troop(self):
        frame = self.frame("refill_stock")
        bot = Mock(r=self.reader)
        driver = GameMaintenance(bot, pt, (0, 0))
        guardian, card = driver.find_training_card(frame, ["Guardians"])
        self.assertEqual((guardian, card["stock"], card["training"]), ("Guardians", 4346, 300))
        alternative, card = driver.find_training_card(frame, ["Guardians", "Dúnedain"])
        self.assertEqual((alternative, card["stock"], card["training"]), ("Dúnedain", 16024, None))
        bot.swipe.assert_not_called()
        bot.tap.assert_not_called()

    def test_read_exact_outfit_identity_and_separate_refill_notice(self):
        before = self.reader.maintenance_status(self.frame("dain"))
        self.assertEqual((before["commander"], before["command"], before["complete_roster"]),
                         ("Dáin Ironfoot", {"used": 55, "capacity": 66}, False))
        self.assertEqual(before["visible_reserves"]["Guard of the Tower"], 8704)
        self.assertEqual(before["positioned_labels"], ["Guardian"])
        after = self.reader.maintenance_status(self.frame("refill_after"))
        self.assertEqual(after["troop_gained"], {"Guardian": 1136})
        self.assertEqual(after["visible_formation_counts"], [6600])
        self.assertEqual(after["command"], {"used": 66, "capacity": 66})
        self.assertFalse(after["reserve_delta_verified"])

    def test_refill_survey_stops_at_native_auto_without_confirmation_input(self):
        frame = self.frame("refill_draft")
        bot = Mock(r=self.reader, last_im=frame, frame_current=True, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        observation = driver.survey_outfit("Dáin Ironfoot", "Guardian")
        self.assertEqual(observation, {"panel": "army_auto_confirmation", "draft_allocation": None})
        bot.tap.assert_not_called()
        bot.swipe.assert_not_called()

    def test_read_exact_barracks_stock_without_opening_conscript(self):
        outfit, army, city, barracks = map(self.frame, ("dain", "refill_after", "settlement", "refill_stock"))
        bot = Mock(r=self.reader, last_im=outfit, frame_current=True, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        driver.opened = "Outfit"
        button = self.reader.find_text(city, "^Barracks$", (105, 750, 360, 819))
        actions = [(outfit, driver.back, army), (army, driver.back, city),
                   (city, pt(button[0], button[1] - 75), barracks)]
        seen = []

        def navigate(point, *, verified_frame):
            previous, expected, following = actions[len(seen)]
            self.assertIs(verified_frame, previous)
            self.assertEqual(point, expected)
            seen.append(point)
            bot.last_im = following

        bot.tap.side_effect = navigate
        bot.wait_for.side_effect = lambda check, limit: bot.last_im if check(bot.last_im) else None
        result = driver.inspect_refill_stock("Guardian")
        self.assertEqual(result, {"source": "Barracks", "troop": "Guardian", "stock": 4346,
                                  "training": 300, "observed_at": 100})
        self.assertEqual(len(seen), 3)
        bot.swipe.assert_not_called()

    def test_saved_army_distinguishes_displayed_zero_from_a_clipped_count(self):
        armies = {row["name"]: row["troop_count"] for row in self.reader.armies(self.frame("all_armies"))}
        self.assertEqual(armies["Gandalf the Grey"], 0)
        self.assertIsNone(armies["Boromir"])

    def test_healing_draft_receipt_and_owned_inventory(self):
        draft = self.frame("qualification_final_heal_draft")
        tokens = self.reader.read(draft, *ROSTER_BOX)
        self.assertEqual(sum(chosen for chosen, _ in treatment_rows(tokens, draft=True).values()), 167)
        y = treatment_slider(tokens, "guardian")
        self.assertIsNotNone(gold_slider_thumb(draft, pt, 853, 1331, y))
        self.assertEqual(treatment_quote(self.reader.read(draft, 570, 605, 1380, 779)), (1742, 1_800_000))
        self.assertEqual(self.reader.active_treatment(self.frame("qualification_final_heal_receipt"))["units"], 167)
        self.assertEqual(self.reader.active_treatment(self.frame("heal_second_after"))["remaining_seconds"], 0)
        before = self.reader.treatment_speed_inventory(self.frame("heal_speed"))
        after = self.reader.treatment_speed_inventory(self.frame("heal_speed_after"))
        self.assertEqual(before["visible_items"][ITEM]["owned"] - after["visible_items"][ITEM]["owned"], 1)
        self.assertGreater(before["remaining_seconds"] - after["remaining_seconds"], 10800)

    def test_combined_footer_matches_separate_reads_and_recognizes_tight_counter(self):
        for name in ("heal_empty", "heal_complete", "heal_before", "heal_after", "heal_second", "heal_second_after",
                     "qualification_final_heal_draft", "qualification_final_heal_receipt",
                     "qualification_overlap_heal_draft", "qualification_overlap_heal_receipt"):
            with self.subTest(name=name):
                image = self.frame(name)
                combined = self.reader.treatment_footer(image)
                self.assertEqual(combined["draft"], self.reader.treatment_draft(image))
                self.assertEqual(combined["active"], self.reader.active_treatment(image))
                if combined["draft"]:
                    self.assertEqual(combined["quote"], treatment_quote(self.reader.read(image, 570, 605, 1380, 779)))
        self.assertEqual(self.reader.treatment_footer(self.frame("qualification_overlap_heal_receipt"))["active"]["units"], 72)

    def test_saved_native_select_all_replays_without_scrolling(self):
        evidence = os.getenv("RTW_HEAL_REPLAY_ROOT")
        if not evidence:
            self.skipTest("saved Select All sequences were not supplied")
        root = Path(evidence)
        trials = [
            ("shire-heal-qualification-1", "frame-01.jpg", "frame-02.jpg", 640, 1230, 307),
            ("shire-full-roster-1", "frame-09.jpg", "frame-10.jpg", 640, 2292, 573),
            ("rtw4-heal-quote-refusal-fe360a0", "frame-06.jpg", "frame-08.jpg", 1456, 2292, 573),
            ("rtw4-heal-quote-refusal-fe360a0", "frame-06.jpg", "frame-09.jpg", 1280, 2292, 573),
            ("shire-integrated-fe360a0/heal-all-0209", "frame-15.jpg", "frame-18.jpg", 1920, 2292, 573),
            ("shire-recover-b292311/heal-roster-0237", "trace-frame-09.jpg", "trace-frame-09.jpg", 640, 3118, 779),
        ]
        replayed = 0
        for folder, initial, selected, width, cost, duration in trials:
            with self.subTest(folder=folder, selected=selected, width=width):
                before, after = (root / folder / filename for filename in (initial, selected))
                if not (before.is_file() and after.is_file()):
                    continue
                images = [cv2.imread(str(source)) for source in (before, after)]
                self.assertTrue(all(image is not None for image in images))
                idle, draft = [cv2.resize(image, (width, round(width * 9 / 16)), interpolation=cv2.INTER_CUBIC)
                               if image.shape[1] != width else image for image in images]
                bot = Mock(r=self.reader, last_im=idle, frame_current=True, last_frame_at=100,
                           plan={"session_id": "fixture", "apothecary": {"enabled": True, "threshold_percent": 0}})
                bot.now.return_value = 100
                bot.maintenance.totals.return_value = {"heal_spend": {}}
                bot.tap.side_effect = lambda *args, **kwargs: setattr(bot, "last_im", draft)
                bot.wait_for.side_effect = lambda check, limit: bot.last_im if check(bot.last_im) else None
                driver = GameMaintenance(bot, pt, (0, 0))
                with patch.object(driver, "scan_treatment", side_effect=AssertionError("native draft scanned")):
                    observed = driver.observe("heal", None)
                self.assertTrue(observed.get("ready"), observed)
                self.assertEqual((observed["native_treatment"], observed["heal_cost"], observed["duration_seconds"]),
                                 ("all", {"grain": cost}, duration))
                self.assertIsNone(driver.prepared[1]["units"])
                self.assertIs(driver.prepared[3], draft)
                bot.tap.assert_called_once()
                self.assertFalse(bot.tap.call_args.kwargs.get("mutation"))
                bot.swipe.assert_not_called()
                replayed += 1
        if not replayed:
            self.skipTest("none of the archived Select All sequences were supplied")

    def test_real_active_receipt_binds_exact_names_counts_and_timer(self):
        frame = self.frame("qualification_final_heal_receipt")
        bot = Mock(r=self.reader, last_im=frame, frame_current=True, last_frame_at=100)
        driver = GameMaintenance(bot, pt, (0, 0))
        selection = {"guard of the tower": 4, "guardian": 73, "herald": 54, "dunedain": 36}
        intent = {"selection": selection, "units": 167, "duration_seconds": 120, "at": 98}

        receipt = driver.heal_receipt(intent)

        self.assertTrue(receipt["accepted_quote"])
        self.assertEqual(receipt["job"]["selection"], selection)
        self.assertEqual(receipt["job"]["remaining_seconds"], 128)
        bot.tap.assert_not_called()
        bot.swipe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
