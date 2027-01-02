"""Deterministic tests. No emulator, host input, or network access."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

from benchmark_capture import raw_loopback_capture
from collections import OrderedDict
from control import ControlChanged, read_object, runner_lock, validate_plan
from copy import deepcopy
import numpy as np
import sweeper as s


TIME = 1798801400
MOB = 40, (120, 340), "Marshal"
FIXTURE_HOME = (315, 480)
PLAN = {"plan_id": "test", "sweep": [{"commander": "Isildur", "min_level": 30, "max_level": 45,
                                     "min_stamina": 30, "min_power": 60000, "max_march_minutes": 5}]}
ROW = {"name": "Isildur", "y": 130, "stamina": 150, "power": 70940, "level": 43}


class Device:
    serial, package, display = "fixture", "com.familia.lotr", 0

    def __init__(self):
        self.taps = []
        self.frame = "armies"
        self.failure = None

    def tap(self, x, y):
        self.taps.append((x, y))
        if self.failure:
            raise self.failure
        if (x, y) == s.SWEEP:
            self.frame = "armies"
        if (x, y) == s.SEND:
            self.frame = "reports"
        if (x, y) == s.BATTLE_CHART:
            self.frame = "chart"
        if (x, y) == s.BATTLE_CHART_CLOSE:
            self.frame = "reports"

    def shot(self):
        return self.frame


class Reader:
    target = (40, [120, 340])
    row = ROW
    order_data = (True, 279, 20)
    outcome = "Victory"

    def screen(self, frame, *, fast=True):
        return frame

    def army_order_footer_visible(self, frame):
        return False

    def world_map_menu_visible(self, frame):
        return False

    def overworld_modal(self, frame):
        return "land overview" if frame == "owned forts" else None

    def notification_visible(self, frame):
        return frame == "reports"

    def card(self, frame):
        return MOB if frame == "map" else None

    def map_selection(self, frame):
        return "neutral", None

    def centered_land_details(self, frame):
        return None

    def castle_icon(self, frame):
        return False

    def sweep_target(self, frame):
        return self.target if frame == "armies" else None

    def armies(self, frame):
        return [self.row]

    def order(self, frame):
        return self.order_data

    def observed_sweeping_marches(self, frame):
        return ()

    def encounter_difficulty(self, frame):
        return "evenly matched"

    def target_power(self, frame):
        return 51810

    def battle_evidence(self, frame):
        return {"gems": 72, "commander_xp": 39988}, 20

    def battle_chart(self, frame):
        return False

    def battle_detail(self, frame):
        return {"commander": "Isildur", "coordinates": [120, 340], "level": 40, "reported_at": TIME + 82}

    def read(self, frame, *box):
        return [(self.outcome, 200, 180)]


class RoutingMaintenanceDriver:
    def __init__(self, test, previews, proofs):
        self.test, self.previews, self.proofs = test, previews, proofs
        self.kinds = {kind for kind, _ in previews}
        self.observations, self.inputs = [], []
        self.restore = True

    def observe(self, kind, subject):
        self.observations.append((kind, subject))
        frame = self.previews.get((kind, subject))
        return {"observed_at": self.test.now, **deepcopy(frame)} if frame is not None else None

    def submit(self, kind, intent):
        subject = (s.normalized(intent["commander"]) if kind in ("refill", "recall_speedup")
                   else intent["queue_id"] if kind == "training" else None)
        slot = kind, subject
        self.test.assertEqual(read_object(s.P("maintenance_receipts.json"), {})["pending"], intent)
        self.inputs.append(slot)
        self.previews[slot] = self.proofs[slot]

    def return_to_sweep(self, check_control):
        check_control()
        if self.restore:
            self.test.device.frame = "map"
        return self.restore


class SweepTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = patch.object(s, "HERE", folder.name)
        paths.start()
        self.addCleanup(paths.stop)
        self.device, self.reader = Device(), Reader()
        self.now = TIME
        s.write_json("plan.json", PLAN)
        self.bot = self.make_bot()

    def make_bot(self, once=False):
        bot = s.Sweeper(self.device, self.reader, s.CONFIG, clock=lambda: self.now,
                        sleep=lambda seconds: setattr(self, "now", self.now + seconds),
                        once=once, monotonic=lambda: self.now)
        bot.reload()
        bot.home_coordinates = FIXTURE_HOME
        bot.highlighted = lambda frame, y: y == 130
        bot.report_highlighted = lambda frame, y: y == 180
        bot.last_snapshot = float("inf")
        return bot

    def commit(self):
        return self.bot.commit_dispatch(self.bot.shot(), MOB, "Isildur", 279)

    def journal(self):
        return read_object(s.P("dispatch.json"), {})

    def test_observed_heal_refusal_retains_current_frames_through_runner_exit(self):
        from decision_evidence import DecisionEvidence

        folder = Path(s.P(".tmp/decision-evidence"))
        self.bot.decision_evidence = DecisionEvidence(folder)
        self.bot.source = {"git_revision": "build"}
        self.bot.run_id = "replay"
        native = np.zeros((720, 1280, 3), dtype=np.uint8)

        def refuse_heal():
            with self.bot.watch_screen("maintenance", 20):
                self.bot.input_awaiting_capture = "prior-input"
                current = self.bot.record_frame(native, self.now, 0, 0)
                self.bot.annotate_decision_frame(current, "treatment_total", roster_command_units=300)
                self.bot.observe_maintenance("heal", None, "full wounded roster or selected quantities unreadable")
            return 0

        self.assertEqual(self.bot.run(refuse_heal), 0)
        self.assertEqual(self.bot.capture_count, 1)
        self.assertEqual(self.device.taps, [])
        with ZipFile(folder / "heal-refused.zip") as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            self.assertEqual(manifest["run_id"], "replay")
            self.assertEqual(manifest["git_revision"], "build")
            self.assertEqual(manifest["plan_revision"], self.bot.revision)
            self.assertEqual(manifest["frames"][0]["after_input"], "prior-input")
            self.assertEqual(manifest["frames"][0]["observations"]["treatment_total"]["roster_command_units"], 300)
        self.assertEqual(read_object(s.P("report.json"), {})["decision_evidence"]["latest"]["heal-refused"]["status"],
                         "saved")

    def test_recall_survey_archives_the_matching_native_return_without_an_input(self):
        from decision_evidence import DecisionEvidence

        folder = Path(s.P(".tmp/decision-evidence"))
        self.bot.decision_evidence = DecisionEvidence(folder)
        self.addCleanup(self.bot.decision_evidence.close)
        self.bot.observer = Mock()
        self.bot.report = Mock()
        home = (566, 930)
        origin = [579, 927]
        commander = "Gandalf the White"
        self.bot.current_return_orders = Mock(return_value={s.normalized(commander): {
            "coordinates": origin, "home": list(home)}})
        driver = self.bot.maintenance_driver = Mock(home=("Owner", home))

        def inspect(name, expected, portrait):
            self.assertEqual((name, expected, portrait), (commander, {"origin": origin, "destination": list(home)}, None))
            self.bot.record_frame(np.zeros((720, 1280, 3), dtype=np.uint8), self.now, 0, 0)
            return {"panel": "returning_army", "commander": commander, "source": origin, "destination": list(home),
                    "observed_at": self.now, "remaining_seconds": 71, "timer_source": "named map countdown"}

        driver.inspect_recall.side_effect = inspect
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.bot.survey_maintenance("recall", commander), 0)
        self.bot.decision_evidence.close()
        self.assertEqual(self.device.taps, [])
        driver.submit.assert_not_called()
        with ZipFile(folder / "recall-survey.zip") as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
        self.assertEqual(manifest["decision"]["route"], {"origin": origin, "destination": list(home)})
        evidence = manifest["frames"][0]["observations"]["return_survey"]
        self.assertEqual((evidence["commander"], evidence["remaining_seconds"], evidence["timer_source"]),
                         (commander, 71, "named map countdown"))

    def test_recall_offer_survey_restores_the_map_and_reports_an_unverified_offer(self):
        self.bot.observer = Mock()
        self.bot.report = Mock()
        home = (566, 930)
        origin = [579, 927]
        commander = "Gandalf the White"
        self.bot.current_return_orders = Mock(return_value={s.normalized(commander): {
            "coordinates": origin, "home": list(home)}})
        driver = self.bot.maintenance_driver = Mock(home=("Owner", home), opened="return speedup offer")
        route = {"panel": "returning_army", "commander": commander, "remaining_seconds": 71}
        driver.restore_after_recall_survey.return_value = True
        for offer in (route, {**route, "panel": "return_speedup_offer", "gem_cost": None}):
            with self.subTest(offer=offer), contextlib.redirect_stdout(io.StringIO()):
                driver.restore_after_recall_survey.reset_mock()
                driver.inspect_recall_offer.return_value = offer
                result = self.bot.survey_maintenance("recall", commander, recall_offer=True)
                self.assertEqual(result, int(offer["panel"] != "return_speedup_offer"))
                driver.restore_after_recall_survey.assert_called_once()
        driver.inspect_recall.assert_not_called()
        driver.submit.assert_not_called()
        self.assertEqual(self.device.taps, [])

    def test_unpaired_conscript_selector_preserves_refusal_evidence(self):
        self.bot.retain_decision_evidence = Mock()
        reason = "Conscript selector could not be paired with the troop's exact Barracks stock"
        self.bot.observe_maintenance("training", "upper_left", reason)
        self.bot.retain_decision_evidence.assert_called_once_with(
            "training-refused", reason, kind="training", subject="upper_left", pending=None)

    @unittest.skipUnless(os.getenv("RTW_MAINTENANCE_FIXTURES"), "saved Outfit frames were not supplied")
    def test_wrong_outfit_row_retains_the_examined_identity_regions_without_refilling(self):
        from decision_evidence import DecisionEvidence
        from maintenance_live import GameMaintenance

        root = Path(os.environ["RTW_MAINTENANCE_FIXTURES"])
        army, wrong = (s.cv2.imread(str(root / name)) for name in ("all_armies.png", "dain.png"))
        self.assertTrue(all(frame is not None for frame in (army, wrong)))
        evidence = self.bot.decision_evidence = DecisionEvidence(Path(s.P(".tmp/decision-evidence")))
        self.addCleanup(evidence.close)
        self.bot.r = s.Reader(inference_threads=2)
        driver = GameMaintenance(self.bot, s.pt, s.BACK)
        driver.text = Mock(return_value=(1336, 753))
        self.device.frame = army

        def tap(*point):
            self.device.taps.append(point)
            self.device.frame = wrong

        def capture():
            self.now += 1.1
            return self.device.frame

        self.device.tap, self.device.shot = tap, capture
        self.assertIsNone(driver.open_selected_outfit(self.bot.shot(), "Isildur"))
        self.assertEqual(len(self.device.taps), 1)
        self.assertIsNone(driver.prepared)
        self.bot.observe_maintenance("refill", "Isildur", "named Outfit reserves unavailable")
        evidence.close()
        with ZipFile(evidence.directory / "maintenance-refused.zip") as bundle:
            frame = json.loads(bundle.read("manifest.json"))["frames"][-1]
            gate = frame["gates"]["refill_outfit_stock"]
            self.assertEqual(frame["first_unmet_gate"], "refill_outfit_stock")
            self.assertFalse(gate["matched"])
            self.assertEqual(gate["interpretation"], "Expected Isildur, Outfit identifies Dáin Ironfoot")
            self.assertIn(frame["annotated_file"], bundle.namelist())
            self.assertTrue(gate["regions"])

    def test_unknown_navigation_uses_only_verified_back_and_stops_at_the_map(self):
        self.device.frame = "outer"
        back = (0.04, 0.04)
        self.reader.visible_back_control = lambda frame: back if frame in ("outer", "middle", "inner") else None
        self.reader.recovery_header = lambda frame: np.full((24, 96), {
            "outer": 0, "middle": 70, "inner": 140,
        }[frame], dtype=np.uint8)
        next_scene = {"outer": "middle", "middle": "inner", "inner": "map"}

        def tap(x, y):
            self.assertEqual((x, y), back)
            self.device.taps.append((x, y))
            self.device.frame = next_scene[self.device.frame]

        self.device.tap = tap
        self.assertEqual(self.bot.to_map(), "map")
        self.assertEqual(self.device.taps, [back, back, back])

    def test_unknown_navigation_does_not_retry_a_loop_or_an_unavailable_back_button(self):
        self.device.frame = "outer"
        back = (0.04, 0.04)
        self.reader.visible_back_control = lambda frame: back if frame in ("outer", "middle") else None
        self.reader.recovery_header = lambda frame: np.full(
            (24, 96), 70 if frame == "middle" else 0, dtype=np.uint8)

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "middle" if self.device.frame == "outer" else "outer"

        self.device.tap = tap
        self.assertIsNone(self.bot.recover_with_visible_back(self.bot.shot()))
        self.assertEqual(self.device.taps, [back, back])
        self.device.frame = "foreign"
        self.assertIsNone(self.bot.recover_with_visible_back(self.bot.shot()))
        self.bot.journal["pending"] = {"commander": "Isildur"}
        self.device.frame = "outer"
        self.assertIsNone(self.bot.recover_with_visible_back(self.bot.shot()))
        self.assertEqual(self.device.taps, [back, back])

    def test_empty_sweep_survey_opens_one_owned_fort_and_checks_its_native_search_origin(self):
        self.bot.observer = Mock()
        self.bot.report = Mock()
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        destination, excluded = (319, 480), (316, 480)
        self.bot.plan["forts"] = {"enabled": True, "excluded": ["316,480"], "preferred": ["319,480"]}
        self.bot.to_map = self.bot.shot
        self.device.frame = "map"
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.land_overview_entry = Mock(return_value=(0.55, 0.08))
        self.reader.land_overview_title = lambda frame: frame == "owned forts"
        self.reader.owned_fort_catalog = Mock(return_value={"count": 3, "complete": True, "visible_forts": [
            {"name": "Excluded", "base": excluded, "point": (0.34, 0.32), "access": "owned"},
            {"name": "Preferred", "base": destination, "point": (0.64, 0.42), "access": "owned"},
            {"name": "Distant", "base": (350, 490), "point": (0.76, 0.42), "access": "owned"},
        ]})
        self.reader.panel = lambda frame: (45, destination, 1, 3) if frame == "result" else (45, destination, None, None)
        # The observed run spent ~18s opening the list, focusing the fort and
        # getting the result. Each native transition progressed independently.
        def open_search_panel(frame):
            self.now += 9
            return self.bot.shot()

        self.bot.open_search_panel = Mock(side_effect=open_search_panel)

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = {1: "owned forts", 2: "map", 3: "result"}[len(self.device.taps)]
            self.now += {1: 4, 2: 4, 3: 2}[len(self.device.taps)]

        self.device.tap = tap
        self.assertTrue(self.bot.observe_forts_when_idle())
        self.assertEqual(self.device.taps, [(0.55, 0.08), (0.64, 0.42), s.GO])
        self.assertEqual(self.bot.fort_catalog["survey"]["origin"], destination)
        self.assertEqual(self.bot.fort_catalog["survey"]["result_count"], 3)
        self.assertEqual(self.bot.fort_catalog["survey"]["state"], "native fort search count verified")
        self.assertIsNone(self.bot.journal["pending"])

    def test_fort_survey_visits_a_distinct_owned_base_even_outside_the_home_search_radius(self):
        self.bot.observer = Mock()
        self.bot.report = Mock()
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.bot.plan["forts"] = {"enabled": True}
        near, far = (319, 480), (390, 480)
        entry = (0.55, 0.08)
        destinations = {(0.64, 0.42): near, (0.66, 0.42): far}
        self.bot.to_map = lambda: self.bot.shot()
        self.device.frame = "map"
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.land_overview_entry = Mock(return_value=entry)
        self.reader.land_overview_title = lambda frame: frame == "owned forts"
        self.reader.owned_fort_catalog = Mock(return_value={"count": 2, "complete": True, "visible_forts": [
            {"name": "Nearby", "base": near, "point": (0.64, 0.42), "access": "owned"},
            {"name": "Distant", "base": far, "point": (0.66, 0.42), "access": "owned"},
        ]})
        origin = FIXTURE_HOME

        def tap(x, y):
            nonlocal origin
            self.device.taps.append((x, y))
            if (x, y) == entry:
                self.device.frame = "owned forts"
            elif (x, y) in destinations:
                origin = destinations[x, y]
                self.device.frame = "map"
            else:
                self.assertEqual((x, y), s.GO)
                self.device.frame = "result"

        self.reader.panel = lambda frame: (45, origin, 0, 0) if frame == "result" else (45, origin, None, None)
        self.bot.open_search_panel = Mock(side_effect=lambda frame: self.bot.shot())
        self.device.tap = tap
        self.assertTrue(self.bot.observe_forts_when_idle())
        self.device.frame = "map"
        self.assertTrue(self.bot.observe_forts_when_idle())
        self.assertFalse(self.bot.observe_forts_when_idle())
        self.assertEqual(self.device.taps, [entry, (0.64, 0.42), s.GO, entry, (0.66, 0.42), s.GO])
        self.assertEqual([row["base"] for row in self.bot.fort_catalog["surveys"]], [near, far])
        self.assertIsNone(self.bot.journal["pending"])

    def test_previous_viable_fort_changes_survey_order_but_cannot_supply_a_current_quote(self):
        near, viable = (319, 480), (350, 490)
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan.update(session_id="current", forts={"enabled": True})
        s.write_json("plan.json", self.bot.plan)
        self.bot.revision = s.plan_revision(self.bot.plan)
        self.bot.fort_catalog = {"visible_forts": [{"name": "Near", "base": near, "access": "owned"},
                                                 {"name": "Known productive", "base": viable, "access": "owned"}],
                                 "surveys": []}
        self.bot.prior_fort_report = {"session_id": "current", "effective_plan_revision": self.bot.revision,
                                     "emulator": self.bot.binding[0], "forts": {"catalog": {"surveys": [
                                         {"base": list(viable), "origin": list(viable), "capacity": 2,
                                          "occupied_slots": 0, "eligible_targets": [(45, (351, 491), "Ents")]}
                                     ]}}}
        self.bot.focus_owned_fort = Mock(return_value=None)
        self.assertTrue(self.bot.survey_owned_fort_origin(self.bot.shot()))
        self.bot.focus_owned_fort.assert_called_once_with(self.bot.last_im, viable)
        self.assertNotIn("eligible_targets", self.bot.fort_catalog["survey"])
        self.bot.prior_fort_report["forts"]["catalog"]["surveys"].append(
            {"base": list(near), "origin": list(near), "capacity": 5, "occupied_slots": 0, "result_count": 6})
        self.bot.focus_owned_fort.reset_mock()
        self.assertTrue(self.bot.survey_owned_fort_origin(self.bot.shot()))
        self.bot.focus_owned_fort.assert_called_once_with(self.bot.last_im, near)
        self.assertNotIn("eligible_targets", self.bot.fort_catalog["survey"])

        self.bot.prior_fort_report["effective_plan_revision"] = "other-plan"
        self.assertEqual(self.bot.prior_viable_forts(), set())
        self.assertEqual(self.device.taps, [])

    def test_verified_fort_survey_priority_survives_an_idle_restart_and_expires_on_new_empty_count(self):
        base = (350, 490)
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan.update(session_id="current", forts={"enabled": True})
        self.bot.revision = s.plan_revision(self.bot.plan)
        survey = {"base": base, "origin": base, "capacity": 2, "occupied_slots": 0, "result_count": 4}
        self.bot.fort_catalog = {"surveys": [survey], "revision": self.bot.revision}
        self.bot.report("fort survey complete")
        self.bot.prior_fort_report = s.read_object(s.P("report.json"), {})
        self.bot.fort_catalog = None
        self.bot.report("idle after restart")
        self.bot.prior_fort_report = s.read_object(s.P("report.json"), {})
        self.assertEqual(self.bot.prior_viable_forts(), {base})

        self.bot.local_home = (FIXTURE_HOME[0] + 1, FIXTURE_HOME[1])
        self.assertEqual(self.bot.prior_viable_forts(), set())
        self.bot.local_home = FIXTURE_HOME
        self.bot.fort_catalog = {"surveys": [{**survey, "result_count": 0}], "revision": self.bot.revision}
        self.bot.report("fort search empty")
        self.bot.prior_fort_report = s.read_object(s.P("report.json"), {})
        self.bot.fort_catalog = None
        self.assertEqual(self.bot.prior_viable_forts(), set())

    def test_owned_fort_survey_records_native_empty_notice_without_a_count(self):
        self.bot.observer = Mock()
        self.bot.report = Mock()
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.bot.plan["forts"] = {"enabled": True}
        fort = (319, 480)
        self.bot.fort_catalog = {"visible_forts": [{"name": "Fort", "base": fort, "access": "owned"}], "surveys": []}
        self.bot.focus_owned_fort = Mock(side_effect=lambda page, base: self.bot.shot())
        self.bot.open_search_panel = Mock(side_effect=lambda frame: self.bot.shot())
        self.reader.panel = lambda frame: (45, fort, None, None)
        self.reader.read = lambda frame, *box: [("No suitableland tile", 741, 391)] if frame == "empty" else []
        self.device.frame = "search"

        def search(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "empty"

        self.device.tap = search
        self.assertTrue(self.bot.survey_owned_fort_origin(self.bot.shot()))
        self.assertEqual(self.device.taps, [s.GO])
        self.assertEqual(self.bot.fort_catalog["survey"]["result_count"], 0)
        self.assertEqual(self.bot.fort_catalog["survey"]["state"], "native fort search count verified")
        self.assertIsNone(self.bot.journal["pending"])

    def test_owned_fort_focus_requires_one_fresh_authorized_catalog_entry(self):
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.reader.owned_fort_catalog = Mock()
        self.device.frame = "stale overview"
        stale = self.bot.shot()
        self.device.frame = "owned forts"
        page = self.bot.shot()
        self.assertIsNone(self.bot.focus_owned_fort(stale, (319, 480)))
        self.reader.owned_fort_catalog.assert_not_called()

        owned = {"name": "Same Name", "base": (319, 480), "point": (0.64, 0.42), "access": "owned"}
        other = {**owned, "base": (320, 480), "point": (0.66, 0.42)}
        for catalog in (None, {"visible_forts": [other]}, {"visible_forts": [owned, owned]},
                        {"visible_forts": [{**owned, "access": "unknown"}]}):
            with self.subTest(catalog=catalog):
                self.reader.owned_fort_catalog.return_value = catalog
                self.assertIsNone(self.bot.focus_owned_fort(page, owned["base"]))
        self.assertEqual(self.device.taps, [])

        self.reader.owned_fort_catalog.return_value = {"visible_forts": [other, owned]}
        self.reader.world_map_menu_visible = lambda frame: frame == "map"

        def choose(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "map"

        self.device.tap = choose
        self.assertEqual(self.bot.focus_owned_fort(page, owned["base"]), "map")
        self.assertEqual(self.device.taps, [owned["point"]])
        self.reader.owned_fort_catalog.assert_called_with(page, "Owner", FIXTURE_HOME)
        self.assertIsNone(self.bot.journal["pending"])

    def test_owned_fort_catalog_focus_opens_the_centered_owned_tile_before_reading_slots(self):
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        base = (319, 480)
        row = {"name": "Fort", "base": base, "point": (.64, .42), "access": "owned"}
        self.bot.fort_catalog = {"survey": {"base": base}}
        self.bot.run_context = {"mode": "continuous"}
        self.reader.owned_fort_catalog = Mock(return_value={"visible_forts": [row]})
        self.reader.world_map_menu_visible = lambda frame: frame in ("focused", "fort card")
        self.reader.screen = lambda frame, **kwargs: "map" if frame in ("focused", "fort card") else frame
        self.reader.centered_owned_tile = lambda frame: (.5, .48) if frame == "focused" else None
        self.reader.owned_fort_controls = lambda frame, *identity, **binding: (
            {"occupied_slots": 0, "capacity": 2, "move": (.7, .57)} if frame == "fort card" else None)
        self.device.frame = "owned forts"

        def tap(x, y):
            self.device.taps.append((x, y))
            if (x, y) == row["point"]:
                self.now += 8
                self.device.frame = "focused"
            else:
                self.now += 4
                self.device.frame = "fort card"

        self.device.tap = tap
        with self.bot.watch_screen("survey owned fort search", 18):
            self.assertEqual(self.bot.focus_owned_fort(self.bot.shot(), base), "fort card")
        self.assertEqual(self.device.taps, [row["point"], (.5, .48)])
        self.assertEqual(self.bot.fort_catalog["survey"]["capacity"], 2)
        self.assertIsNone(self.bot.journal["pending"])

    def test_fort_move_survey_only_opens_the_exact_owned_preview_without_submitting(self):
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        base = (319, 480)
        survey = {"base": base, "name": "Fort", "origin": base, "result_count": 6,
                  "eligible_targets": [(40, (320, 481), "Marshal")]}
        self.bot.to_map = lambda: self.bot.shot()
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.land_overview_entry = lambda frame: (.9, .4) if frame == "map" else None
        self.reader.land_overview_title = lambda frame: frame == "owned forts"
        self.bot.focus_owned_fort = Mock(side_effect=lambda page, coordinates: self.bot.shot())
        controls = {"occupied_slots": 2, "capacity": 2, "move": (.7, .57)}
        self.reader.owned_fort_controls = lambda frame, *identity, **binding: controls if frame == "owned forts" else None
        self.reader.fort_move_destination = lambda frame, name, point: frame == "armies" and point == base
        self.bot.observe_fort_move_commander = Mock()
        self.bot.retain_decision_evidence = Mock()
        self.bot.recover_native_map = Mock()

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "owned forts" if (x, y) == (.9, .4) else response

        self.device.tap = tap
        for occupied_slots, response, expected in ((2, "armies", False), (0, "map", False), (0, "armies", True)):
            with self.subTest(occupied=occupied_slots, response=response):
                self.device.frame = "map"
                self.bot.shot()
                self.device.taps.clear()
                self.bot.retain_decision_evidence.reset_mock()
                self.bot.recover_native_map.reset_mock()
                controls["occupied_slots"] = occupied_slots
                self.assertEqual(self.bot.survey_owned_fort_move(survey), expected)
                self.assertEqual(self.device.taps, [(.9, .4)] + ([(.7, .57)] if occupied_slots == 0 else []))
                self.assertIsNone(self.bot.journal["pending"])
                if occupied_slots:
                    self.bot.retain_decision_evidence.assert_not_called()
                else:
                    self.bot.retain_decision_evidence.assert_called_once()
                    self.bot.recover_native_map.assert_called_once_with(response)
                    self.assertEqual(survey["move_observation"], "army chooser" if expected else "unclassified")

    def test_final_fort_move_uses_one_verified_input_with_durable_intent_before_device_tap(self):
        from forts import Fort, FortMoveOrigin, FortMoveQuote, TransferObservation

        destination = (501, 1013)
        self.bot.plan["forts"] = {"enabled": True, "preferred": ["501,1013"]}
        self.bot.observer = Mock()
        binding = tuple(self.bot.binding)
        fort = Fort(destination, "owned", 2, self.now, self.bot.revision, binding)
        survey = {"name": "300 Iron", "base": destination, "origin": destination, "eligible_targets": [MOB]}
        frame = self.bot.shot()
        preview_id = self.bot.trace_epoch + self.bot.capture_count
        origin = FortMoveOrigin("Isildur", FIXTURE_HOME, self.now, self.bot.revision, binding,
                                "native named commander base")
        driver = self.bot.fort_transfer_driver = Mock()
        driver.origin.return_value = origin
        driver.observations.return_value = ()
        self.bot.highlighted_army_rows = lambda view: [ROW]
        self.bot.visible_army_rows = lambda view: [ROW]
        self.reader.fort_move_destination = lambda *args: True
        self.reader.fort_move_quote = Mock(return_value=FortMoveQuote(s.FORT_MOVE_CONFIRM, 60, 20, 150))

        def tap(x, y):
            order, = read_object(s.P("fort_transfers.json"), {})["orders"]
            self.assertEqual((order["commander"], order["destination"], order["state"]),
                             ("Isildur", [501, 1013], "submission_unverified"))
            self.assertEqual(order["preview_frame_id"], preview_id)
            self.device.taps.append((x, y))
            self.device.frame = "native transfer route"
            self.now += 1
            driver.observations.return_value = (TransferObservation(
                "Isildur", FIXTURE_HOME, destination, "traveling", 59, self.now, binding,
                "native commander transfer route"),)

        self.device.tap = tap
        self.bot.observe_fort_move_commander(frame, survey, fort=fort, started_at=self.now)
        self.assertEqual(survey["move_observation"], "transfer attempted")
        self.assertEqual(self.device.taps, [s.FORT_MOVE_CONFIRM])
        self.assertIsNone(self.bot.journal["pending"])
        self.assertEqual(self.bot.fort_transfers.orders()[0]["state"], "traveling")
        self.assertTrue(self.bot.refill_has_active_march("Isildur"))
        self.assertFalse(self.bot.refill_has_active_march("Balin"))
        self.assertEqual(self.bot.check_row(ROW, MOB)[1], "commander fort transfer unresolved")
        self.bot.observe_fort_transfer_receipts(self.bot.last_im)
        driver.observations.assert_called_once()

    def test_verified_fort_move_steps_survive_the_home_to_fort_transition_time(self):
        base = (560, 889)
        survey = {"name": "Ruins", "base": base, "origin": base, "eligible_targets": [MOB]}
        move = (.7, .57)

        def phase_frame(frame, elapsed):
            self.now += elapsed
            self.device.frame = frame
            return self.bot.shot()

        # Delays from the live path: open the list after two Backs, verify the fort,
        # then wait for the Move chooser. Each transition genuinely changes the screen.
        self.bot.open_owned_fort_list = lambda frame: phase_frame("owned forts", 11)
        self.bot.focus_owned_fort = lambda frame, destination: phase_frame("fort card", 6.5)
        self.reader.owned_fort_controls = lambda frame, *identity, **binding: (
            {"occupied_slots": 0, "capacity": 5, "move": move} if frame == "fort card" else None)
        self.reader.fort_move_destination = lambda frame, name, point: frame == "armies" and point == base
        self.bot.observe_fort_move_commander = Mock()
        self.bot.recover_native_map = Mock()

        def tap(x, y):
            self.device.taps.append((x, y))
            self.now += 3
            self.device.frame = "armies"

        self.device.tap = tap
        self.assertTrue(self.bot.survey_owned_fort_move(survey))
        self.bot.observe_fort_move_commander.assert_called_once()
        self.assertEqual(self.device.taps, [move])

    def test_repeated_verified_stage_does_not_extend_a_progress_deadline(self):
        with self.bot.watch_screen("fort preparation", 6, progress_seconds=8):
            self.now += 5
            self.bot.mark_workflow_progress(("owned fort controls", (560, 889)))
            self.now += 7
            self.bot.mark_workflow_progress(("owned fort controls", (560, 889)))
            self.bot.workflow_checkpoint()
            self.now += 1
            with self.assertRaisesRegex(s.ScreenStalled, "fort preparation exceeded"):
                self.bot.workflow_checkpoint()

    def test_fort_move_submission_never_backs_out_of_the_native_transition(self):
        base = (560, 889)
        survey = {"name": "Ruins", "base": base, "origin": base, "eligible_targets": [MOB]}
        move = (.7, .57)
        self.device.frame = "owned forts"
        self.bot.open_owned_fort_list = lambda frame: self.bot.shot()
        self.bot.focus_owned_fort = lambda frame, destination: self.bot.shot()
        self.reader.owned_fort_controls = lambda *args, **kwargs: {"occupied_slots": 0, "capacity": 5, "move": move}
        self.reader.fort_move_destination = lambda frame, *args: frame == "armies"
        self.bot.recover_native_map = Mock()

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "armies"

        def submitted(*args, **kwargs):
            survey["move_observation"] = "transfer attempted"
            self.device.frame = "fading Move"
            self.bot.shot()

        self.device.tap = tap
        self.bot.observe_fort_move_commander = submitted
        self.assertTrue(self.bot.survey_owned_fort_move(survey))
        self.bot.recover_native_map.assert_not_called()
        self.assertEqual(self.device.taps, [move])

    def test_fort_list_waits_for_current_toolbar_after_search_closes(self):
        entry = (.9, .4)
        self.device.frame = "fading search"
        self.bot.to_map = self.bot.shot
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.land_overview_entry = lambda frame: entry if frame == "map" else None
        self.reader.land_overview_title = lambda frame: frame == "owned forts"

        def shot():
            frame = self.device.frame
            if frame == "fading search":
                self.device.frame = "map"
            return frame

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "owned forts"

        self.device.shot, self.device.tap = shot, tap
        self.assertEqual(self.bot.open_owned_fort_list(), "owned forts")
        self.assertEqual(self.bot.open_owned_fort_list(self.bot.last_im), "owned forts")
        self.assertEqual(self.device.taps, [entry])

    def test_native_fort_quote_progresses_from_named_town_source_to_durable_move(self):
        from fort_live import NativeFortTransfer
        from forts import Fort, FortMoveQuote

        base = (501, 1013)
        self.bot.local_home, self.bot.observer = FIXTURE_HOME, Mock()
        self.bot.plan["forts"] = {"enabled": True}
        town = Mock()
        town.inspect_in_town_army.return_value = {"panel": "army_in_town", "commander": "Isildur"}
        self.bot.fort_transfer_driver = NativeFortTransfer(self.bot, town, s.pt)
        self.reader.fort_move_destination = lambda *args: True
        self.reader.fort_move_quote = lambda *args: FortMoveQuote(s.FORT_MOVE_CONFIRM, 250, 20, 150)
        self.reader.focused_march_route = lambda frame: None
        self.bot.highlighted_army_rows = lambda frame: [ROW]
        self.bot.visible_army_rows = lambda frame: [ROW]
        self.bot.scheduled_work_due = lambda: False
        self.bot.search_scene = lambda frame: "armies"
        self.bot.report = Mock()
        survey = {"name": "300 Iron", "base": base, "origin": base, "eligible_targets": [MOB],
                  "cursor": (40, base, 1, 3), "capacity": 2, "occupied_slots": 0}
        frame = self.bot.shot()
        fort = Fort(base, "owned", 2, self.now, self.bot.revision, tuple(self.bot.binding))

        self.bot.observe_fort_move_commander(frame, survey, fort=fort, started_at=self.now)
        self.assertTrue(survey["move_origin_needed"])
        self.assertEqual(self.device.taps, [])
        self.assertTrue(self.bot.resume_owned_fort_preparation({"surveys": [survey]}))
        town.inspect_in_town_army.assert_called_once_with("Isildur")
        self.assertEqual(survey["state"], "native named settlement army verified")
        self.assertEqual(self.device.taps, [])

        self.bot.observe_fort_move_commander(frame, survey, fort=fort, started_at=self.now)
        self.assertEqual(self.device.taps, [s.FORT_MOVE_CONFIRM])
        order, = self.bot.fort_transfers.active()
        self.assertEqual(order["origin"], list(FIXTURE_HOME))
        self.assertEqual(order["destination"], list(base))
        self.assertEqual(order["state"], "submission_unverified")
        self.bot.observe_fort_move_commander(self.bot.last_im, survey, fort=fort, started_at=self.now)
        self.assertEqual(self.device.taps, [s.FORT_MOVE_CONFIRM])

    def test_native_fort_readback_requires_exact_named_route_or_garrison(self):
        from fort_live import NativeFortTransfer

        driver = NativeFortTransfer(self.bot, Mock(), s.pt)
        base = (501, 1013)
        order = {"commander": "Isildur", "origin": list(FIXTURE_HOME), "destination": list(base)}
        frame = self.bot.shot()
        route = {"commander": "Isildur", "source": list(FIXTURE_HOME), "destination": list(base)}
        self.reader.focused_march_route = Mock(return_value=route)
        self.reader.focused_march_countdown = Mock(return_value=200)
        self.reader.stationed_fort_commander = Mock(return_value=False)
        receipt, = driver.observations(frame, [order])
        self.assertEqual((receipt.state, receipt.remaining_seconds), ("traveling", 200))

        self.reader.focused_march_route.return_value = {**route, "destination": [502, 1013]}
        self.assertEqual(list(driver.observations(frame, [order])), [])
        driver.arrival_names[base] = "300 Iron"
        self.assertEqual(list(driver.observations(frame, [order])), [])
        self.reader.stationed_fort_commander.return_value = True
        receipt, = driver.observations(frame, [order])
        self.assertEqual((receipt.state, receipt.evidence), ("stationed", "native stationed fort roster"))

    def test_fort_arrival_uses_native_search_and_does_not_delay_incomplete_readback(self):
        from fort_live import NativeFortTransfer

        driver = NativeFortTransfer(self.bot, Mock(), s.pt)
        base = (501, 1013)
        order = {"id": "move-one", "destination": list(base)}
        self.device.frame = "search"
        self.reader.land_overview_title = lambda frame: frame == "owned forts"
        self.reader.owned_fort_catalog = lambda *args: {
            "visible_forts": [{"base": base, "access": "owned", "name": "300 Iron"}]
        }
        self.bot.local_owner, self.bot.local_home = "owner", FIXTURE_HOME
        self.bot.retain_decision_evidence = Mock()
        self.bot.annotate_decision_frame = Mock()

        def open_list(frame):
            self.assertEqual(frame, "search")
            self.device.frame = "owned forts"
            return self.bot.shot()

        def focus(overview, destination):
            self.assertEqual((overview, destination), ("owned forts", base))
            if finding[0] is None:
                return None
            self.device.frame = finding[0]
            return self.bot.shot()

        finding = [None]
        self.bot.open_owned_fort_list = Mock(side_effect=open_list)
        self.bot.focus_owned_fort = Mock(side_effect=focus)
        self.assertIsNone(driver.focus_arrival(self.bot.shot(), order))
        self.bot.focus_owned_fort.assert_called_once()
        self.assertNotIn(order["id"], driver.arrival_checks)
        self.device.frame, finding[0] = "search", "fort"
        self.assertEqual(driver.focus_arrival(self.bot.shot(), order), "fort")
        self.assertEqual(self.bot.focus_owned_fort.call_count, 2)
        self.bot.retain_decision_evidence.assert_called_once()

    def test_native_fort_eta_preempts_optional_maintenance_window(self):
        from forts import Fort, FortMoveQuote, Transfer

        self.bot.local_home, self.bot.local_owner = FIXTURE_HOME, "owner"
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.fort_transfer_driver = Mock()
        base, binding = (501, 1013), tuple(self.bot.binding)
        transfer = Transfer("Isildur", FIXTURE_HOME, base, self.bot.revision, binding)
        fort = Fort(base, "owned", 2, self.now, self.bot.revision, binding)
        quote = FortMoveQuote(s.FORT_MOVE_CONFIRM, 250, 20, 150)
        self.assertIsNotNone(self.bot.fort_transfers.begin(transfer, fort, quote, "session", self.now))
        self.assertIsNone(self.bot.deferred_maintenance_at(22))
        self.now += 243
        self.assertEqual(self.bot.deferred_maintenance_at(22), self.now + 7)
        self.now += 7
        self.assertEqual(self.bot.deferred_maintenance_at(22), self.now)
        self.bot.fort_transfers.expire(self.now)
        self.assertIsNone(self.bot.deferred_maintenance_at(22))

    def test_stationed_fort_search_locks_the_native_cursor_after_exact_fort_focus(self):
        base, camera = (560, 889), (561, 890)
        self.reader.panel = lambda frame: (45, native_origin[0], 1, 6)
        self.bot.ready_fort_sweep_bases = lambda: [base]
        self.bot.annotate_decision_frame = Mock()
        self.bot.open_owned_fort_list = lambda frame: self.bot.shot()
        self.bot.set_search_level = lambda frame, requested: requested

        def focus(overview, selected):
            self.assertEqual(selected, base)
            if verified_fort[0]:
                self.bot.fort_map_base = base
            self.device.frame = "map"
            return self.bot.shot()

        def open_panel(frame):
            self.device.frame = "search"
            return self.bot.shot()

        self.bot.focus_owned_fort, self.bot.open_search_panel = focus, open_panel
        native_origin, verified_fort = [camera], [False]
        self.assertFalse(self.bot.accept_fort_sweep_panel(self.bot.shot()))
        self.assertFalse(self.bot.open_stationed_fort_search(base, 45, self.bot.last_im))
        verified_fort[0] = True
        self.assertTrue(self.bot.open_stationed_fort_search(base, 45, self.bot.last_im))
        self.assertEqual(self.bot.sweep_fort_base, base)
        self.assertTrue(self.bot.local_scope_allows(camera))
        self.assertFalse(self.bot.local_scope_allows((559, 888)))
        self.assertTrue(self.bot.accept_fort_sweep_panel(self.bot.last_im))
        self.bot.set_sweep_fort_base(None)
        native_origin[0] = (562, 890)
        self.assertFalse(self.bot.open_stationed_fort_search(base, 45, self.bot.last_im))

    def test_native_fort_quote_waits_for_the_same_highlight_and_an_enabled_control(self):
        from fort_live import NativeFortTransfer
        from forts import Fort, FortMoveQuote

        base = (501, 1013)
        self.bot.local_home = FIXTURE_HOME
        self.bot.fort_transfer_driver = NativeFortTransfer(self.bot, Mock(), s.pt)
        self.reader.fort_move_destination = lambda *args: True
        self.reader.fort_move_quote = lambda frame, *args: (FortMoveQuote(s.FORT_MOVE_CONFIRM, 250, 20, 150)
                                                          if frame == "settled" else None)
        self.bot.highlighted_army_rows = lambda frame: [ROW] if frame != "wrong" else [dict(ROW, name="Balin")]
        self.bot.visible_army_rows = lambda frame: [ROW]
        fort = Fort(base, "owned", 2, self.now, self.bot.revision, tuple(self.bot.binding))

        def read_later(matches, **kwargs):
            self.device.frame = later
            fresh = self.bot.shot()
            return fresh if matches(fresh) else None

        self.bot.wait_for = read_later
        for later, expected in [("settled", 250), ("wrong", None)]:
            with self.subTest(later=later):
                survey = {"name": "300 Iron", "base": base, "origin": base, "eligible_targets": [MOB]}
                self.device.frame = "fading"
                self.bot.observe_fort_move_commander(self.bot.shot(), survey, fort=fort, started_at=self.now)
                self.assertEqual(survey.get("move_seconds"), expected)
        self.assertEqual(self.device.taps, [])

    def station_for_sweep(self, commander="Isildur", base=(501, 1013), *, origin=FIXTURE_HOME, arrival=True):
        from forts import Fort, FortMoveQuote, Transfer, TransferObservation

        journal = self.bot.fort_transfers
        binding, revision = tuple(self.bot.binding), self.bot.revision
        fort = Fort(base, "owned", 2, self.now, revision, binding)
        transfer = Transfer(commander, origin, base, revision, binding)
        attempt = journal.begin(transfer, fort, FortMoveQuote(s.FORT_MOVE_CONFIRM, 90, 20, 150),
                                self.bot.plan.get("session_id"), self.now)
        if arrival:
            self.now += 1
            self.assertTrue(journal.observe(TransferObservation(
                commander, origin, base, "traveling", 89, self.now, binding,
                "native commander transfer route"), self.now, 2, frame_id=1))
            self.now += 89
            self.assertTrue(journal.observe(TransferObservation(
                commander, origin, base, "stationed", None, self.now, binding,
                "native stationed fort roster"), self.now, 2, frame_id=2))
        return attempt

    def setup_fort_sweep(self):
        s.write_json("plan.json", {**PLAN, "session_id": "fort", "local_search_radius": 40,
                                   "forts": {"enabled": True}})
        self.bot.reload()
        self.bot.local_home, self.bot.local_owner = FIXTURE_HOME, "Owner"

    def test_local_restart_uses_fresh_stationed_search_and_sends_from_that_base(self):
        self.setup_fort_sweep()
        station_id = self.station_for_sweep()
        self.bot = self.make_bot()
        fort = (501, 1013)
        panel = (45, fort, 2, 4)
        self.device.frame = panel
        self.reader.screen = lambda frame, **kwargs: "search" if frame == panel else frame
        self.reader.panel = lambda frame: panel if frame == panel else (None,) * 4
        self.bot.go_anchor = Mock(return_value=False)
        self.bot.run_continuous = Mock(return_value=0)

        self.assertEqual(self.bot.run_local("Owner", FIXTURE_HOME), 0)
        self.bot.go_anchor.assert_not_called()
        self.assertEqual(self.bot.probe("current", 45), (45, 4))
        self.assertEqual(self.bot.search_result, panel)
        self.assertEqual(self.bot.home_coordinates, FIXTURE_HOME)
        self.assertFalse(self.bot.local_scope_allows((502, 1013)))
        self.device.frame = "armies"
        self.now += 1
        self.assertEqual(self.commit(), "pending")
        order = self.journal()["pending"]
        self.assertEqual((order["home"], order["fort_station_id"], order["settlement"]),
                         (list(fort), station_id, list(FIXTURE_HOME)))
        self.assertEqual(self.device.taps, [s.SEND])

    def test_fort_sweep_restarts_and_recalls_on_its_exact_reverse_route(self):
        self.setup_fort_sweep()
        station_id = self.station_for_sweep()
        fort = (501, 1013)
        self.now += 4
        order = {"commander": "Isildur", "attempted_at": self.now - 2, "home": list(fort),
                 "settlement": list(FIXTURE_HOME), "fort_station_id": station_id,
                 "coordinates": [506, 1014], "binding": self.bot.binding, "session_id": "fort",
                 "eta_at": self.now + 60, "march_seconds": 60}
        self.bot.save_journal(None, [], marches=[order])
        self.bot = self.make_bot()
        self.bot.run_continuous = Mock(return_value=0)
        self.bot.go_anchor = Mock(return_value=False)
        self.assertEqual(self.bot.run_local("Owner", FIXTURE_HOME), 0)
        self.bot.go_anchor.assert_not_called()
        self.assertEqual(self.bot.current_return_routes(), {})
        finished = {**order, "eta_at": self.now, "report_checked_at": self.now}
        self.bot.save_journal(None, [finished], marches=[])
        self.assertEqual(self.bot.current_return_routes(), {
            "isildur": {"origin": [506, 1014], "destination": list(fort)}})
        self.assertFalse(self.bot.sweep_order_matches_base({**finished, "fort_station_id": "other"}, FIXTURE_HOME))
        self.assertFalse(self.bot.sweep_order_matches_base({**finished, "home": [1, 2]}, FIXTURE_HOME))
        self.assertFalse(self.bot.sweep_order_matches_base({**finished, "commander": "Balin"}, FIXTURE_HOME))

    def test_stationed_and_unknown_armies_are_kept_out_of_settlement_sweep_and_refill(self):
        self.setup_fort_sweep()
        work = self.bot.plan | {"sweep": [*PLAN["sweep"], {**PLAN["sweep"][0], "commander": "Balin"}]}
        s.write_json("plan.json", work)
        self.bot.reload()
        fort = (501, 1013)
        self.station_for_sweep()
        self.device.frame = "map"
        self.reader.march_rail = Mock(return_value=())
        self.bot.shot()
        self.assertEqual(self.bot.ready_fort_sweep_bases(), [fort])
        self.assertNotIn("isildur", self.bot.maintenance_roster()["named"])
        self.assertEqual(self.bot.check_sweep_row(ROW, MOB)[1], "commander is stationed at another base")
        self.assertEqual(self.bot.check_sweep_row({**ROW, "name": "Balin"}, MOB)[1], "")
        self.station_for_sweep(base=(502, 1014), origin=fort, arrival=False)
        self.bot.fort_transfers.expire(self.now + 1000)
        self.assertEqual(self.bot.ready_fort_sweep_bases(), [])
        self.assertIsNone(self.bot.requalifiable_order("Isildur"))
        self.assertEqual(self.bot.check_sweep_row(ROW, MOB)[1], "commander fort transfer unresolved")
        self.assertEqual(self.bot.check_sweep_row({**ROW, "name": "Balin"}, MOB)[1], "")
        self.assertEqual(self.device.taps, [])

    def test_draw_holds_only_the_stationed_army_and_its_target(self):
        self.setup_fort_sweep()
        station = self.station_for_sweep()
        fort = (501, 1013)
        target = (506, 1014)
        self.now += 50
        order = {"commander": "Isildur", "attempted_at": self.now - 30,
                 "home": list(fort), "fort_station_id": station, "settlement": list(FIXTURE_HOME),
                 "coordinates": list(target), "binding": self.bot.binding, "session_id": "fort",
                 "eta_at": self.now, "march_seconds": 30, "shortcut_portrait": [50] * 75}
        self.bot.save_journal(None, [], marches=[order])
        self.device.frame = "map"
        self.bot.shot()
        self.reader.march_rail_matches = Mock(return_value={order["attempted_at"]: (527, 90)})
        self.reader.march_rail_activity = Mock(return_value=((527, 90, "draw"),))
        self.bot.observe_march_rail_due()
        self.assertEqual(self.journal()["marches"][0]["engaged_until"], self.now + 90)
        self.assertEqual(self.bot.ready_fort_sweep_bases(), [])
        self.assertEqual(self.bot.current_return_routes(), {})
        self.assertTrue(s.occupied(self.journal()["marches"], coordinates=target))
        self.assertEqual(self.device.taps, [])

    def test_due_fort_arrival_yields_an_empty_search_for_one_fresh_receipt(self):
        self.setup_fort_sweep()
        arrival = self.station_for_sweep(arrival=False)
        self.now += 87
        self.bot.last_game_input = self.now
        self.bot.refresh_stalled_workflow = Mock(return_value=False)
        naps = 0
        nap = self.bot.nap_until_work

        def advance(seconds):
            nonlocal naps
            naps += 1
            self.assertEqual(naps, 1, "a due fort must yield to the scheduler")
            return nap(seconds)

        self.bot.nap_until_work = advance
        self.bot.wait_after_search(20)
        self.assertEqual(self.now, TIME + 90)
        self.assertEqual(self.bot.fort_transfers.active()[0]["id"], arrival)
        self.assertTrue(self.bot.scheduled_work_due())

    def test_local_startup_reconciles_the_due_fort_before_opening_home_search(self):
        from forts import TransferObservation

        self.setup_fort_sweep()
        base = (501, 1013)
        station = self.station_for_sweep(arrival=False)
        self.now += 90
        self.device.frame = "map"
        driver = SimpleNamespace(observations=Mock(return_value=(
            TransferObservation("Isildur", FIXTURE_HOME, base, "stationed", None, self.now,
                                tuple(self.bot.binding), "native stationed fort roster"),)))
        self.bot.fort_transfer_driver = driver
        self.bot.choose_sweep_base = lambda upper: self.bot.set_sweep_fort_base(base)
        self.bot.run_continuous = Mock(return_value=0)
        self.bot.open_local_search = Mock(return_value=None)
        self.assertEqual(self.bot.run_local("Owner", FIXTURE_HOME), 0)
        self.assertEqual(self.bot.fort_transfers.station("Isildur")["id"], station)
        self.bot.open_local_search.assert_not_called()

    def test_unobserved_fort_arrivals_keep_independent_checks_across_restart(self):
        self.setup_fort_sweep()
        first = self.station_for_sweep(arrival=False)
        second = self.station_for_sweep("Balin", (560, 889), arrival=False)
        self.now += 90
        self.bot.fort_transfers.expire(self.now)
        self.bot = self.make_bot()
        driver = SimpleNamespace(observations=Mock(return_value=()), focus_arrival=Mock(return_value=None))
        self.bot.fort_transfer_driver = driver
        self.device.frame = "map"

        self.assertTrue(self.bot.fort_receipt_due())
        self.bot.observe_fort_transfer_receipts(self.bot.shot())
        self.assertEqual([visit.args[1]["id"] for visit in driver.focus_arrival.call_args_list], [first])
        self.assertTrue(self.bot.fort_receipt_due())

        self.bot.observe_fort_transfer_receipts(self.bot.shot())
        self.assertEqual([visit.args[1]["id"] for visit in driver.focus_arrival.call_args_list], [first, second])
        self.assertFalse(self.bot.fort_receipt_due())
        self.assertEqual(self.device.taps, [])

        self.bot = self.make_bot()
        self.bot.fort_transfer_driver = driver
        self.assertFalse(self.bot.fort_receipt_due())
        self.assertEqual(self.bot.fort_transfers.stations(), {})
        self.assertTrue(self.bot.fort_transfers.holds("Isildur"))
        self.assertTrue(self.bot.fort_transfers.holds("Balin"))
        self.bot.observe_fort_transfer_receipts(self.bot.shot())
        self.assertEqual(driver.focus_arrival.call_count, 2)

    def test_fort_outbound_confirmation_requires_the_native_route_from_the_garrison(self):
        self.setup_fort_sweep()
        station = self.station_for_sweep()
        fort = (501, 1013)
        self.now += 1
        order = {"commander": "Isildur", "attempted_at": self.now - 1, "home": list(fort),
                 "settlement": list(FIXTURE_HOME), "fort_station_id": station, "coordinates": [506, 1014],
                 "binding": self.bot.binding, "session_id": "fort", "march_seconds": 60}
        self.bot.save_journal(order, [], marches=[])
        self.device.frame = "map"
        frame = self.bot.shot()
        self.reader.observed_sweeping_marches = Mock(return_value=(
            {"commander": "Isildur", "coordinates": [506, 1014], "remaining_seconds": 59},))
        self.reader.focused_march_route = Mock()
        for source in (None, list(FIXTURE_HOME), [502, 1013]):
            with self.subTest(source=source):
                self.reader.focused_march_route.return_value = ({"commander": "Isildur", "source": source,
                                                                 "destination": [506, 1014]} if source else None)
                self.assertFalse(self.bot.confirm_active_march(order))
                self.assertEqual(self.journal()["pending"], order)
        self.reader.focused_march_route.return_value = {
            "commander": "Isildur", "source": list(fort), "destination": [506, 1014]}
        self.assertTrue(self.bot.confirm_active_march(order))
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.journal()["marches"][0]["verified_departure_base"], list(fort))
        self.assertEqual(self.device.taps, [])
        self.assertTrue(self.bot.is_current_frame(frame))

    def test_blank_march_rail_cannot_accept_arrival_or_reissue_the_same_fort_move(self):
        from forts import Fort, FortMoveQuote, Transfer, TransferObservation

        self.setup_fort_sweep()
        fort = (501, 1013)
        station = self.station_for_sweep()
        self.bot = self.make_bot()
        ledger = self.bot.fort_transfers
        binding, revision = tuple(self.bot.binding), self.bot.revision
        self.device.frame = "map"
        self.reader.march_rail = Mock(return_value=())
        self.bot.shot()
        self.now += 1
        attempted = Transfer("Isildur", FIXTURE_HOME, fort, revision, binding)
        self.assertIsNone(ledger.begin(attempted, Fort(fort, "owned", 1, self.now, revision, binding),
                                       FortMoveQuote(s.FORT_MOVE_CONFIRM, 90, 20, 150), "fort", self.now))
        self.assertEqual(ledger.station("Isildur")["id"], station)
        other = self.station_for_sweep("Balin", base=(502, 1014), arrival=False)
        self.now += 1
        blank_rail = TransferObservation("Balin", FIXTURE_HOME, (502, 1014), "stationed",
                                         None, self.now, binding, "empty march rail")
        self.assertFalse(ledger.observe(blank_rail, self.now, 2))
        self.assertIsNone(ledger.station("Balin"))
        self.assertEqual(ledger.active()[0]["id"], other)
        self.assertEqual(self.device.taps, [])

    def test_final_fort_move_refuses_stale_or_wrong_identity_and_keeps_ambiguous_submission_local(self):
        from dataclasses import replace
        from forts import Fort, FortMoveOrigin, FortMoveQuote

        destination = (501, 1013)
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.observer = Mock()
        binding = tuple(self.bot.binding)
        fort = Fort(destination, "owned", 2, self.now, self.bot.revision, binding)
        survey = {"name": "300 Iron", "base": destination, "origin": destination, "eligible_targets": [MOB]}
        started = self.now
        origin = FortMoveOrigin("Isildur", FIXTURE_HOME, started, self.bot.revision, binding,
                                "native named commander base")
        driver = self.bot.fort_transfer_driver = Mock()
        self.bot.highlighted_army_rows = lambda view: [ROW]
        self.reader.fort_move_quote = Mock(return_value=FortMoveQuote(s.FORT_MOVE_CONFIRM, 60, 20, 150))

        for proof in (replace(origin, commander="Balin"), replace(origin, revision="stale"),
                      replace(origin, observed_at=started - 1), replace(origin, base=destination),
                      replace(origin, evidence="predicted base")):
            driver.origin.return_value = proof
            self.assertFalse(self.bot.commit_fort_transfer(self.bot.shot(), survey, "Isildur", fort, started))
        driver.origin.return_value = origin
        stale = self.bot.shot()
        self.now += 2
        self.assertFalse(self.bot.commit_fort_transfer(stale, survey, "Isildur", fort, started))
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.bot.fort_transfers.orders(), [])

        self.reader.fort_move_quote.return_value = FortMoveQuote(s.SEND, 60, 20, 150)
        self.assertFalse(self.bot.commit_fort_transfer(self.bot.shot(), survey, "Isildur", fort, started))
        self.reader.fort_move_quote.return_value = FortMoveQuote(s.FORT_MOVE_CONFIRM, 60, 20, 150)
        self.bot.highlighted_army_rows = lambda view: [{**ROW, "name": "Balin"}]
        self.assertFalse(self.bot.commit_fort_transfer(self.bot.shot(), survey, "Isildur", fort, started))
        self.bot.highlighted_army_rows = lambda view: [ROW]
        self.bot.observer.permit_input.return_value = False
        with self.assertRaises(s.InputNotInvoked):
            self.bot.commit_fort_transfer(self.bot.shot(), survey, "Isildur", fort, started)
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.bot.fort_transfers.orders()[0]["state"], "not_invoked")
        self.bot.observer.permit_input.return_value = True

        self.device.failure = TimeoutError("device response lost")
        self.assertTrue(self.bot.commit_fort_transfer(self.bot.shot(), survey, "Isildur", fort, started))
        reloaded = self.make_bot()
        self.assertTrue(reloaded.fort_transfers.holds("Isildur"))
        self.assertFalse(reloaded.fort_transfers.holds("Balin"))
        self.assertEqual(self.device.taps, [s.FORT_MOVE_CONFIRM])
        self.assertIsNone(reloaded.journal["pending"])

    def test_conflicting_fort_receipts_from_one_fresh_frame_cannot_release_the_commander(self):
        from forts import Fort, FortMoveQuote, Transfer, TransferObservation

        destination = (501, 1013)
        binding = tuple(self.bot.binding)
        fort = Fort(destination, "owned", 2, self.now, self.bot.revision, binding)
        transfer = Transfer("Isildur", FIXTURE_HOME, destination, self.bot.revision, binding)
        quote = FortMoveQuote(s.FORT_MOVE_CONFIRM, 60, 20, 150)
        self.bot.fort_transfers.begin(transfer, fort, quote, "session", self.now)
        self.now += 1
        frame = self.bot.shot()
        driver = self.bot.fort_transfer_driver = Mock()
        arrived = TransferObservation("Isildur", FIXTURE_HOME, destination, "stationed", None, self.now, binding,
                                      "native stationed fort roster")
        route = TransferObservation("Isildur", FIXTURE_HOME, destination, "traveling", 58, self.now, binding,
                                    "native commander transfer route")
        driver.observations.return_value = arrived, route
        self.bot.observe_fort_transfer_receipts(frame)
        self.assertTrue(self.bot.fort_transfers.holds("Isildur"))
        self.assertFalse(self.bot.fort_transfers.holds("Balin"))
        self.assertEqual(self.bot.fort_transfers.orders()[0]["state"], "submission_unverified")

    def test_fort_commander_preview_uses_the_best_eligible_visible_row_without_mutation(self):
        survey = {"name": "Fort", "base": (319, 480), "eligible_targets": [MOB]}
        rejected = {**ROW, "name": "Excluded", "stamina": 150, "power": 99999}
        slower = {**ROW, "name": "Balin", "stamina": 140}
        chosen = {**ROW, "stamina": 145}
        self.bot.visible_army_rows = lambda frame: [rejected, slower, chosen]
        self.bot.check_row = lambda row, target: ({}, "" if row is not rejected else "excluded")
        self.bot.highlighted_army_rows = lambda frame: [chosen] if frame == "move selected" else []
        self.reader.fort_move_destination = lambda frame, name, base: base == survey["base"] and frame == "move selected"
        self.reader.fort_move_quote = lambda *args: s.FortMoveQuote(s.FORT_MOVE_CONFIRM, 279, 20, 145)

        def tap(frame, commander):
            self.assertEqual((frame, commander), ("move chooser", "Isildur"))
            self.device.frame = "move selected"
            return True

        self.bot.tap_army_row = Mock(side_effect=tap)
        self.device.frame = "move chooser"
        self.bot.observe_fort_move_commander(self.bot.shot(), survey)
        self.bot.tap_army_row.assert_called_once()
        self.assertEqual((survey["move_commander"], survey["move_stamina"]), ("Isildur", 145))
        self.assertEqual((survey["move_seconds"], survey["move_stamina_cost"]), (279, 20))
        self.assertEqual(self.device.taps, [])
        self.assertIsNone(self.bot.journal["pending"])

    def test_owned_fort_card_accepts_native_slot_rows_when_the_card_is_taller(self):
        reader = s.Reader.__new__(s.Reader)
        frame = object()
        card = [("Fort", 306, 168), ("Lv.4", 532, 169), ("Owner", 363, 265),
                ("0/5", 326, 335), ("(319,480)", 356, 580)]
        actions = [("Move", 1023, 402)]

        def tokens(_frame, left, top, right, bottom):
            return [item for item in card + actions if left <= item[1] <= right and top <= item[2] <= bottom]

        reader.read = tokens
        expected = {"occupied_slots": 0, "capacity": 5, "move": s.pt(1023, 402)}
        self.assertEqual(reader.owned_fort_controls(frame, "Fort", "Owner", (319, 480)), expected)
        card[:] = [(label, x - 118, y) for label, x, y in card]
        self.assertEqual(reader.owned_fort_controls(frame, "Fort", "Owner", (319, 480)), expected)
        self.assertIsNone(reader.owned_fort_controls(frame, "Fort", "Different owner", (319, 480)))
        self.assertIsNone(reader.owned_fort_controls(frame, "Fort", "Owner", (319, 481)))
        actions.append(("Move", 1001, 465))
        self.assertEqual(reader.owned_fort_controls(frame, "Fort", "Owner", (319, 480)),
                         {**expected, "move": None})
        card.append(("2/5", 212, 345))
        self.assertIsNone(reader.owned_fort_controls(frame, "Fort", "Owner", (319, 480)))

    def test_fort_targets_yield_then_move_resumes_without_reopening_the_catalog(self):
        base = (319, 480)
        scope = (45, base, 1, 6)
        survey = {"base": base, "origin": base, "cursor": scope,
                  "result_count": 6, "capacity": 2, "occupied_slots": 0, "state": "count verified"}
        row = {"name": "Fort", "base": base, "access": "owned"}
        s.write_json("plan.json", {**PLAN, "forts": {"enabled": True, "minimum_fort_targets": 1}})
        self.bot.reload()
        self.bot.observer = Mock()
        self.bot.report = Mock()
        self.bot.fort_catalog = {"revision": self.bot.revision, "surveys": [survey], "visible_forts": [row]}
        self.bot.to_map = Mock(side_effect=AssertionError("Fort survey reopened the catalog"))
        self.reader.panel = lambda frame: scope if frame == "search" else (None,) * 4
        self.device.frame = "search"
        self.bot.shot()
        prior_captures = self.bot.capture_count
        self.now += 2
        phases = []

        def read(current_scope, minimum):
            phases.append(self.bot.watch_phase["phase"])
            self.assertEqual((current_scope, minimum), (scope, 1))
            return [(45, (320, 481), "Marshal")], 5, None

        self.bot.read_fort_targets = read
        self.bot.survey_owned_fort_move = Mock(return_value=True)
        self.bot.candidates = Mock(side_effect=AssertionError("A completed home search restarted before fort preparation"))
        self.bot.cycle()
        self.bot.survey_owned_fort_move.assert_not_called()
        self.assertEqual(self.bot.capture_count, prior_captures + 1)
        self.assertEqual(phases, ["verify owned fort targets"])
        self.assertEqual(survey["eligible_targets"], [(45, (320, 481), "Marshal")])
        self.assertEqual(survey["state"], "native fort targets verified")
        self.bot.cycle()
        self.bot.survey_owned_fort_move.assert_called_once_with(survey)
        self.assertEqual(survey["state"], "native army chooser observed after fort Move")
        self.bot.candidates.assert_not_called()
        self.assertEqual(self.device.taps, [])

    def test_workflow_yield_before_fort_move_does_not_delay_the_next_real_attempt(self):
        base = (319, 480)
        survey = {"base": base, "origin": base, "cursor": (45, base, 1, 4), "capacity": 2,
                  "occupied_slots": 0, "state": "native fort targets verified",
                  "eligible_targets": [(45, (320, 481), "Marshal")]}
        catalog = {"surveys": [survey]}
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.report = Mock()

        def after_move_input(current):
            self.bot.previous_input = 123
            current["move_open_attempts"] = 1
            raise s.WorkflowRecheck("workflow must yield")

        self.bot.survey_owned_fort_move = Mock(side_effect=[s.WorkflowRecheck("workflow must yield"), False])
        with self.assertRaises(s.WorkflowRecheck):
            self.bot.resume_owned_fort_preparation(catalog)
        self.assertIsNone(survey.get("move_retry_at"))
        self.assertFalse(self.bot.resume_owned_fort_preparation(catalog))
        self.assertIsNone(survey.get("move_retry_at"))

        self.bot.survey_owned_fort_move.side_effect = after_move_input
        with self.assertRaises(s.WorkflowRecheck):
            self.bot.resume_owned_fort_preparation(catalog)
        self.assertGreater(survey["move_retry_at"], self.now)

    def test_prepared_fort_work_runs_before_optional_maintenance_due(self):
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.observer = Mock()
        self.bot.due_scheduled_maintenance = Mock(return_value=True)
        self.bot.fort_catalog = {"revision": self.bot.revision}
        self.bot.resume_owned_fort_preparation = Mock(return_value=True)
        self.assertTrue(self.bot.observe_forts_when_idle(continue_only=True))
        self.bot.resume_owned_fort_preparation.assert_called_once_with(self.bot.fort_catalog)

    def test_verified_fort_origin_resumes_before_a_new_origin_check(self):
        nearest, prepared = (319, 480), (321, 481)

        def survey(base):
            return {"base": base, "origin": base, "cursor": (45, base, 1, 4), "capacity": 2,
                    "occupied_slots": 0, "eligible_targets": [MOB], "state": "native fort targets verified"}

        first = dict(survey(nearest), move_origin_needed=True, move_commander="Balin")
        continuing = dict(survey(prepared), move_origin_at=self.now, move_commander="Isildur", move_seconds=1302)
        self.bot.plan["forts"] = {"enabled": True, "preferred": ["319,480", "321,481"]}
        driver = self.bot.fort_transfer_driver = Mock()
        self.bot.report = Mock()
        self.bot.survey_owned_fort_move = Mock(return_value=True)
        self.assertTrue(self.bot.resume_owned_fort_preparation({"surveys": [first, continuing]}))
        self.bot.survey_owned_fort_move.assert_called_once_with(continuing)
        driver.observe_origin.assert_not_called()

    def test_failed_named_origin_preserves_another_commanders_verified_source(self):
        from fort_live import NativeFortTransfer

        self.bot.local_home, self.bot.fort_map_base = FIXTURE_HOME, (319, 480)
        town = Mock()
        town.inspect_in_town_army.side_effect = [
            {"panel": "army_in_town", "commander": "Isildur"}, None,
        ]
        driver = NativeFortTransfer(self.bot, town, s.pt)
        frame = self.bot.shot()
        proof = driver.observe_origin("Isildur")
        self.assertIsNotNone(proof)
        self.assertIsNone(self.bot.fort_map_base)
        self.assertIsNone(driver.observe_origin("Balin"))
        self.assertEqual(driver.origin(frame, "Isildur"), proof)
        self.assertIsNone(driver.origin(frame, "Balin"))

    def test_fort_move_chooser_can_retry_after_unclassified_post_tap_screen(self):
        base = (319, 480)
        survey = {"base": base, "origin": base, "cursor": (45, base, 1, 4),
                  "result_count": 4, "capacity": 2, "occupied_slots": 0,
                  "state": "native fort targets verified", "eligible_targets": [(45, (320, 481), "Marshal")]}
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.report = Mock()
        catalog = {"surveys": [survey]}

        def chooser(current):
            current["move_observation"] = "unclassified"
            current["move_open_attempts"] = current.get("move_open_attempts", 0) + 1
            return False

        self.bot.survey_owned_fort_move = Mock(side_effect=chooser)
        self.assertTrue(self.bot.resume_owned_fort_preparation(catalog))
        self.assertFalse(self.bot.resume_owned_fort_preparation(catalog))
        self.now = survey["move_retry_at"] + 1
        self.assertTrue(self.bot.resume_owned_fort_preparation(catalog))
        self.assertEqual(self.bot.survey_owned_fort_move.call_count, 2)
        survey["move_observation"] = "commander preview"
        self.now = survey["move_retry_at"] + 1
        self.assertTrue(self.bot.resume_owned_fort_preparation(catalog))
        survey.update(move_observation="commander preview", move_seconds=279, move_stamina_cost=20)
        self.now = survey["move_retry_at"] + 1
        self.assertFalse(self.bot.resume_owned_fort_preparation(catalog))

    def test_fort_search_looks_past_a_single_commander_target_when_other_targets_remain(self):
        base = (319, 480)
        scope = (45, base, 1, 3)
        restricted = (45, (324, 481), "M\u00fbmakil")
        open_target = (45, (325, 482), "Eagles")
        other = (45, (326, 482), "Ents")
        self.bot.plan = {**self.bot.plan, "selection": {"mode": "auto", "exclude": ["Boromir"]},
                         "safety": {"target_commanders": {"Mumakil": {"commanders": ["Aragorn", "Boromir"]}}}}
        for visible, expected in (((restricted, open_target, other), [open_target, restricted]),
                                  ((restricted,), [restricted])):
            with self.subTest(visible=visible):
                examined = []

                def candidates(*args, **kwargs):
                    for target in visible:
                        examined.append(target)
                        self.bot.search_remaining -= 1
                        yield target

                self.bot.search_candidates = candidates
                targets, _, _ = self.bot.read_fort_targets(scope, 1)
                self.assertEqual(targets, expected)
                self.assertEqual(examined, list(visible[:2]))

        self.bot.plan["selection"]["exclude"].append("Aragorn")
        self.assertEqual(self.bot.read_fort_targets(scope, 1)[0], [])

    def test_fort_target_resume_requires_the_same_current_native_result_scope(self):
        base = (319, 480)
        scope = (45, base, 1, 6)
        survey = {"base": base, "origin": base, "cursor": scope,
                  "result_count": 6, "capacity": 2, "occupied_slots": 0, "state": "count verified"}
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.observer = Mock()
        self.bot.fort_catalog = {"revision": self.bot.revision, "surveys": [survey],
                                 "visible_forts": [{"base": base, "access": "owned"}]}
        self.bot.to_map = Mock(side_effect=AssertionError("Lost scope provoked immediate navigation"))
        self.reader.panel = lambda frame: (45, (320, 480), 1, 6)
        self.device.frame = "search"
        self.bot.shot()
        self.bot.read_fort_targets = Mock()
        self.assertFalse(self.bot.observe_forts_when_idle())
        self.bot.read_fort_targets.assert_not_called()
        self.assertEqual(survey["result_count"], 6)
        self.assertGreater(survey["retry_at"], self.bot.now())
        self.assertEqual(self.bot.unsurveyed_owned_forts(self.bot.fort_catalog), [])
        self.now += s.SEARCH_RETRY_SECONDS
        self.assertEqual(self.bot.unsurveyed_owned_forts(self.bot.fort_catalog), [{"base": base, "access": "owned"}])

    def test_fort_target_search_interruption_leaves_native_positive_count_open(self):
        base = (319, 480)
        scope = (45, base, 1, 6)
        survey = {"base": base, "origin": base, "cursor": scope,
                  "result_count": 6, "capacity": 2, "occupied_slots": 0, "state": "count verified"}
        row = {"name": "Fort", "base": base, "access": "owned"}
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.report = Mock()
        catalog = {"surveys": [survey], "visible_forts": [row]}
        self.bot.fort_catalog = catalog
        self.reader.panel = lambda frame: scope if frame == "search" else (None,) * 4
        self.bot.rules = Mock(return_value=[{**PLAN["sweep"][0], "avoid": [], "min_level": 40, "max_level": 45}])
        self.device.frame = "search"
        self.bot.shot()

        def interrupted(*args, **kwargs):
            self.bot.search_remaining = 5
            yield 45, (320, 481), "Marshal"
            return "native search changed origin"

        self.bot.search_candidates = interrupted
        self.bot.plan["forts"]["minimum_fort_targets"] = 2
        self.assertTrue(self.bot.resume_owned_fort_preparation(catalog))
        self.assertEqual(survey["state"], "native fort target scan incomplete")
        self.assertEqual(survey["targets_unexamined"], 5)
        self.assertEqual(survey["eligible_targets"], [(45, (320, 481), "Marshal")])
        self.assertEqual(survey["result_count"], 6)
        self.assertFalse(self.bot.resume_owned_fort_preparation(catalog))
        self.assertEqual(self.bot.unsurveyed_owned_forts(catalog), [])
        self.now = survey["retry_at"] + 1
        self.assertEqual(self.bot.unsurveyed_owned_forts(catalog), [row])

    def test_wrong_fort_search_origin_recovers_without_recording_progress(self):
        self.bot.observer = Mock()
        self.bot.report = Mock()
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.bot.plan["forts"] = {"enabled": True}
        destination = (319, 480)
        entry = (0.64, 0.42)
        self.bot.to_map = self.bot.shot
        self.device.frame = "map"
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.land_overview_entry = Mock(return_value=(0.55, 0.08))
        self.reader.land_overview_title = lambda frame: frame == "owned forts"
        self.reader.owned_fort_catalog = Mock(return_value={"count": 1, "complete": True, "visible_forts": [
            {"name": "Nearby Fort", "base": destination, "point": entry, "access": "owned"},
        ]})
        self.reader.panel = lambda frame: (45, (320, 480), None, None)
        self.bot.recover_native_map = Mock()
        self.bot.mark_workflow_progress = Mock()

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "map" if (x, y) == entry else "owned forts"

        def open_search(frame):
            self.device.frame = "search"
            return self.bot.shot()

        self.device.tap = tap
        self.bot.open_search_panel = open_search
        self.assertTrue(self.bot.observe_forts_when_idle())
        self.assertEqual(self.device.taps, [(0.55, 0.08), entry])
        self.bot.recover_native_map.assert_called_once_with("search")
        self.assertEqual([call.args[0] for call in self.bot.mark_workflow_progress.call_args_list],
                         [("owned-fort-catalog", self.bot.revision), ("scene", "map")])
        self.assertEqual(self.bot.fort_catalog["survey"]["origin"], (320, 480))
        self.assertEqual(self.bot.fort_catalog["survey"]["state"], "native fort search origin differs")
        self.assertIsNone(self.bot.journal["pending"])

    def test_native_recovery_walks_each_verified_parent_to_the_exact_home(self):
        from navigation import NavigationView

        back, discard = (0.04, 0.04), (0.6, 0.69)
        views = {
            "draft": NavigationView("conscript exit", "discard draft", discard),
            "draft closing": NavigationView("blocked modal"),
            "barracks": NavigationView("barracks", "back", back),
            "city": NavigationView("settlement", "back", back),
            "nearby": NavigationView("map"),
            "home": NavigationView("map"),
        }
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)
        self.reader.army_order_footer_visible = lambda frame: False
        self.reader.map_selection = lambda frame: (("settlement", FIXTURE_HOME) if frame == "home"
                                                   else ("land", (316, 480)))
        self.reader.castle_icon = lambda frame: frame == "nearby"
        self.bot.search_scene = lambda frame: "map" if frame in ("nearby", "home") else "other"
        advance = {"draft": "draft closing", "barracks": "city", "city": "nearby", "nearby": "home"}

        def capture():
            frame = self.device.frame
            if frame == "draft closing":
                self.device.frame = "barracks"
            return frame

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = advance[self.device.frame]

        self.device.shot = capture
        self.device.tap = tap
        self.device.frame = "draft"
        result = self.bot.recover_owned_overworld("Home", FIXTURE_HOME, frame=self.bot.shot())
        self.assertEqual(result, "home")
        self.assertEqual(self.device.taps, [discard, back, back, s.CASTLE])

    def test_native_recovery_preserves_pending_and_never_dismisses_a_generic_confirmation(self):
        from navigation import NavigationView

        self.device.frame = "dialog"
        frame = self.bot.shot()
        self.reader.navigation_view = Mock(return_value=NavigationView("blocked modal"))
        self.assertIsNone(self.bot.recover_native_map(frame))
        self.reader.navigation_view.return_value = NavigationView("conscript exit", "discard draft", (0.6, 0.69))
        self.bot.journal["pending"] = {"commander": "Balin"}
        self.assertIsNone(self.bot.recover_native_map(frame))
        self.assertEqual(self.device.taps, [])

    def test_pending_training_can_use_verified_back_edges_without_replaying_the_submission(self):
        from maintenance_live import GameMaintenance
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING

        slot = ("training", "upper_left")
        s.write_json("plan.json", {**PLAN, "session_id": "initial", "training": MAINTENANCE_PLAN["training"]})
        self.bot.reload()
        submit = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: None})
        self.assertEqual(self.bot.maintenance.step("training", self.bot.plan, self.bot.revision, submit,
                                                   self.bot.action_allowed, subject=slot[1]),
                         "pending maintenance has no exact receipt")
        pending = self.bot.maintenance.pending
        back = (.04, .04)
        views = {
            "barracks": s.NavigationView("barracks", "back", back),
            "settlement": s.NavigationView("settlement", "back", back),
            "map": s.NavigationView("map"),
            "dialog": s.NavigationView("blocked modal"),
            "draft": s.NavigationView("conscript exit", "discard draft", (.61, .7)),
            "other building": s.NavigationView("apothecary", "back", back),
        }
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = {"barracks": "settlement", "settlement": "map"}[self.device.frame]

        self.device.tap = tap
        driver = GameMaintenance(self.bot, s.pt, back)
        driver.opened = "Barracks"
        driver.title = lambda frame, label: frame == label.lower()
        driver.settlement = Mock(return_value=False)
        for screen in ("dialog", "draft", "other building"):
            with self.subTest(screen=screen):
                self.device.frame = screen
                self.bot.shot()
                self.assertFalse(driver.recover_to_sweep())
                self.assertEqual(self.device.taps, [])
        self.device.frame = "settlement"
        self.bot.maintenance.data["pending"] = {**pending, "binding": ["different", "game", 0]}
        self.bot.shot()
        self.assertFalse(driver.recover_to_sweep())
        self.assertEqual(self.device.taps, [])
        self.bot.maintenance.data["pending"] = pending
        self.device.frame = "barracks"
        self.bot.shot()
        self.assertTrue(driver.return_to_sweep(self.bot.action_allowed))
        self.assertEqual((self.device.frame, self.device.taps), ("map", [back, back]))
        self.assertEqual(self.bot.maintenance.pending, pending)
        self.assertEqual(read_object(s.P("maintenance_receipts.json"), {})["pending"], pending)
        self.assertEqual(submit.inputs, [slot])

    def test_maintenance_recovery_reaches_map_after_preparation_budget_expires(self):
        from maintenance_live import GameMaintenance

        back = (.04, .04)
        screens = ("conscript", "barracks", "settlement", "map")
        self.reader.navigation_view = lambda frame, scene: (
            s.NavigationView("barracks", "back") if frame == "barracks fading" else
            s.NavigationView(frame, "back", back) if frame != "map" else s.NavigationView("map"))
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)

        def capture():
            self.now += 1.25
            frame = self.device.frame
            if frame == "barracks fading":
                self.device.frame = "barracks"
            return frame

        def tap(x, y):
            self.device.taps.append(((x, y), self.device.frame))
            self.device.frame = ("barracks fading" if self.device.frame == "conscript"
                                 else screens[screens.index(self.device.frame) + 1])

        self.device.shot = capture
        self.device.tap = tap
        driver = GameMaintenance(self.bot, s.pt, back)
        for stale in (False, True):
            with self.subTest(stale=stale):
                self.bot.navigation_edge = None
                self.device.taps.clear()
                self.device.frame = "conscript"
                self.bot.shot()
                driver.opened = "Conscript"
                with self.bot.watch_screen("maintenance", 2):
                    self.now += 3 if stale else 0
                    self.assertTrue(self.bot.leave_maintenance(driver))
                self.assertEqual(self.device.taps, [(back, screen) for screen in screens[:-1]])
                self.assertEqual(self.device.frame, "map")
                self.assertIsNone(self.bot.navigation_edge)
                self.assertIsNone(self.bot.maintenance.pending)

    def test_native_recovery_observes_the_parent_after_a_slow_transition(self):
        from navigation import NavigationView

        back = (0.04, 0.04)
        frames = iter(("army", "army fading", "army fading", "settlement", "map"))
        views = {
            "army": NavigationView("army", "back", back),
            # Real captures can show the departing title over an already-visible parent.
            "army fading": NavigationView("army", "back"),
            "settlement": NavigationView("settlement", "back", back),
            "map": NavigationView("map"),
        }
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)

        def capture():
            self.now += 2
            return next(frames)

        self.device.shot = capture
        recovered = self.bot.recover_native_map(self.bot.shot())
        self.assertEqual(recovered, "map")
        self.assertEqual(self.device.taps, [back, back])

    def test_fort_close_keeps_its_navigation_edge_while_the_overlay_lingers(self):
        close = (0.95, 0.12)
        views = {
            "fort": s.NavigationView("land overview", "close native map panel", close),
            "closing": s.NavigationView("blocked modal"),
            "map": s.NavigationView("map"),
        }
        states = iter(("fort", "closing", "closing", "closing", "map"))
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)

        def capture():
            self.now += 4
            return next(states)

        self.device.shot = capture
        with self.assertRaisesRegex(s.ScreenStalled, "recover native map"):
            self.bot.recover_native_map(self.bot.shot())
        self.assertIsNotNone(self.bot.navigation_edge)
        self.assertEqual(self.device.taps, [close])
        self.assertTrue(self.bot.recover_stalled_workflow())
        self.assertIsNone(self.bot.navigation_edge)
        self.assertEqual(self.device.taps, [close])

    def test_blocked_navigation_archives_the_examined_parent_without_extra_inputs(self):
        from decision_evidence import DecisionEvidence

        directory = Path(s.P(".tmp/decision-evidence"))
        evidence = self.bot.decision_evidence = DecisionEvidence(directory)
        self.addCleanup(evidence.close)
        self.bot.cfg = {**self.bot.cfg, "ocr_width": 320}
        close = (.95, .12)
        fort = np.zeros((360, 640, 3), dtype=np.uint8)
        blocked = np.full_like(fort, 20)
        self.reader.navigation_view = lambda frame, scene: (
            s.NavigationView("land overview", "close native map panel", close)
            if frame[0, 0, 0] == 0 else s.NavigationView("blocked modal"))
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)

        @contextlib.contextmanager
        def regions():
            yield {("Fixed OCR", 10, 10, 40, 24): None}

        self.reader.collect_examined_regions = regions
        frames = iter((fort, blocked, blocked, blocked))

        def capture():
            self.now += 4
            return next(frames)

        self.device.shot = capture
        with self.assertRaisesRegex(s.ScreenStalled, "recover native map"):
            self.bot.recover_native_map(self.bot.shot())
        self.assertEqual(self.device.taps, [close])
        self.assertEqual(self.bot.capture_count, 4)
        self.assertIsNotNone(self.bot.navigation_edge)
        evidence.close()
        with ZipFile(directory / "navigation-refused.zip") as bundle:
            details = json.loads(bundle.read("manifest.json"))
            marked = [row for row in details["frames"] if row.get("annotated_file")]
            self.assertTrue(marked, "the archive should identify the unverified navigation parent")
            frame = marked[0]
            self.assertEqual(frame["first_unmet_gate"], "native_navigation_parent")
            gate = frame["gates"]["native_navigation_parent"]
            self.assertFalse(gate["matched"])
            self.assertEqual(gate["interpretation"], "land overview parent verification observed blocked modal")
            self.assertEqual(gate["regions"], [["Fixed OCR", 10, 10, 40, 24]])
            self.assertEqual(frame["viewport"], {"recognition_px": [0, 0, 320, 180], "native_px": [0, 0, 640, 360]})
            self.assertIn(frame["annotated_file"], bundle.namelist())

    def test_native_recovery_accepts_map_arriving_while_a_control_is_absent(self):
        from navigation import NavigationView

        frames = iter(("army fading", "map"))
        self.reader.navigation_view = lambda frame, scene: (
            NavigationView("army", "back") if frame == "army fading" else NavigationView("map"))
        self.device.shot = lambda: next(frames)

        self.assertEqual(self.bot.recover_native_map(self.bot.shot()), "map")
        self.assertEqual(self.device.taps, [])

    def test_preview_or_unknown_ack_does_not_count_as_sent(self):
        self.assertEqual(self.commit(), "pending")
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.journal()["pending"]["cost"], 20)
        self.device.frame = "unknown"
        self.now += 180
        self.assertFalse(self.bot.check_reports())
        self.assertEqual(self.device.taps, [s.SEND])

    def test_only_explicit_pre_input_rejection_clears_dispatch_intent(self):
        self.device.failure = ControlChanged("Connection changed during input")
        with self.assertRaisesRegex(ControlChanged, "during input"):
            self.commit()
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertEqual(self.journal()["pending"]["commander"], "Isildur")

    def test_matching_battle_chart_is_bound_to_the_durable_receipt(self):
        s.write_json("plan.json", {**PLAN, "session_id": "chart"})
        self.bot.reload()
        self.bot.start_session()
        self.reader.battle_evidence = lambda frame: ({"gems": 1, "stone": 1200}, None)
        self.reader.battle_chart = lambda frame: frame == "chart"
        self.reader.battle_chart_losses = lambda frame, battle: {"wounded": 4, "dead": 7, "removed_from_army": 11}
        self.assertEqual(self.commit(), "pending")
        self.now += 90
        self.assertTrue(self.bot.check_reports())
        self.assertFalse(self.bot.check_reports())
        self.assertEqual(self.device.taps, [s.SEND, s.BATTLE_CHART, s.BATTLE_CHART_CLOSE])
        receipt, = self.journal()["receipts"]
        self.assertEqual(receipt["losses"], 11)
        self.assertEqual(receipt["casualties"]["wounded"], 4)
        self.assertEqual(self.bot.session()["totals"]["dead"]["known_total"], 7)

    def test_recovery_pages_require_fresh_settled_report_list(self):
        self.device.frame = "first"
        self.device.swipe = Mock()
        self.reader.screen = lambda frame: "reports"
        self.reader.read = lambda frame, *box: [("Victory", 190, 180), ("Defeat", 190, 270), (frame, 300, 195)]
        first = self.bot.shot()
        candidates = iter(("first", "moving", "older", "older"))

        def wait(predicate, limit):
            for state in candidates:
                self.device.frame = state
                frame = self.bot.shot()
                if predicate(frame):
                    return frame
            return None

        self.bot.wait_for = wait
        visited = set()
        self.assertEqual(self.bot.next_report_page(first, visited), "older")
        self.assertIsNone(self.bot.next_report_page(first, visited))
        self.device.swipe.assert_called_once()

    def test_recover_only_exact_durable_targets_and_preserve_unknown_losses(self):
        orders = [{"binding": self.bot.binding, "commander": name, "level": 40, "coordinates": [x, y],
                   "reported_at": timestamp, "attempted_at": TIME, "cost": 10,
                   "result": "victory", "losses": None, "loss_review_pending": True}
                  for x, y, timestamp, name in ((120, 340, TIME + 1, "Isildur"),
                                                (121, 340, TIME + 2, "Balin"))]
        self.bot.save_journal(None, orders)
        self.bot.check_reports = Mock(side_effect=[True, False])
        self.assertEqual(self.bot.recover_casualties([(120, 340, TIME)]), 1)
        self.bot.check_reports.assert_not_called()
        self.assertEqual(self.bot.recover_casualties([(120, 340, TIME + 1), (121, 340, TIME + 2)]), 1)
        self.assertEqual([entry.args[0] for entry in self.bot.check_reports.call_args_list], orders[::-1])
        self.assertEqual(self.journal()["receipts"], orders)
        self.assertFalse(self.bot.add_casualties(orders[0], {"wounded": 48, "dead": 74, "removed_from_army": 121}))
        self.assertTrue(self.bot.add_casualties(orders[0], {"wounded": 48, "dead": 74, "removed_from_army": 122}))
        self.assertFalse(self.bot.add_casualties(orders[0], {"wounded": 48, "dead": 74, "removed_from_army": 122}))
        self.assertEqual(self.journal()["receipts"][0]["losses"], 122)
        self.assertIsNone(self.journal()["receipts"][1]["losses"])

    def test_quick_report_keeps_unknown_losses_without_blocking_troop_readiness(self):
        plan = {**PLAN, "session_id": "quick", "selection": {"include": ["Isildur", "Balin"]},
                "apothecary": {"enabled": True, "threshold_percent": 0, "max_resource_spend": {"grain": 1000}}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        class HealAdapter:
            kinds = {"heal"}

        self.bot.maintenance_driver = HealAdapter()
        flow = self.bot.maintenance
        schedule = flow.updated_schedule("quick", self.bot.revision, "heal", None,
                                         self.now + 180, "no wounded troops displayed")
        flow.save({**flow.data, "schedule": schedule})

        def read_evidence(frame):
            self.assertEqual(self.device.taps[-1], s.BACK)
            self.assertEqual(frame, "reports")
            return {"grain": 200}, None

        self.reader.battle_evidence = read_evidence
        self.bot.read_battle_chart = lambda battle: self.fail("Quick receipt opened the chart")
        self.reader.battle_chart = lambda frame: self.fail("A recognized summary was checked as a chart")
        self.bot.report_rows = lambda frame: [(120, "victory"), (180, "victory")]
        self.bot.wait_for_screen = lambda expected, limit=0: "map"
        self.assertEqual(self.commit(), "pending")
        self.now += 90
        self.assertTrue(self.bot.check_reports(quick=True))
        self.assertEqual(self.device.taps, [s.SEND, s.BACK])
        receipt, = self.journal()["receipts"]
        self.assertTrue(receipt["loss_review_pending"])
        self.assertIsNone(receipt["losses"])
        self.assertGreater(flow.next_check("quick", self.bot.revision, "heal", None)["at"], self.now)
        self.assertEqual(self.bot.check_row(ROW)[1], "")
        self.assertEqual(self.bot.check_row({**ROW, "name": "Balin"})[1], "")
        self.assertTrue(self.bot.add_casualties(receipt, {"wounded": 4, "dead": 2, "removed_from_army": 6}))
        self.assertEqual(flow.next_check("quick", self.bot.revision, "heal", None)["at"], self.now)
        self.assertEqual(self.device.taps, [s.SEND, s.BACK])
        self.assertEqual(self.bot.check_row(ROW)[1], "")
        totals = self.bot.session()["totals"]
        self.assertEqual(totals["losses"], {"known_total": 6, "unreadable_receipts": 0, "verified_receipts": 1})
        self.assertEqual(totals["completed"], 1)
        self.assertEqual(totals["rewards"]["grain"]["known_total"], 200)

    def test_report_row_wait_rejects_previous_detail_and_changed_outcome(self):
        previous = self.reader.battle_detail("reports")
        self.assertFalse(self.bot.report_row_ready("reports", 180, "victory", previous))
        self.reader.battle_detail = lambda frame: {**previous, "reported_at": previous["reported_at"] + 4}
        self.assertFalse(self.bot.report_row_ready("reports", 180, "defeat", previous))
        self.assertTrue(self.bot.report_row_ready("reports", 180, "victory", previous))

    def test_readiness_retries_immediately_when_capture_already_exceeds_poll_interval(self):
        elapsed = 0.0
        sleeps = []

        def capture():
            nonlocal elapsed
            elapsed += 0.75
            return elapsed

        self.bot.monotonic = lambda: elapsed
        self.bot.shot = capture
        self.bot._sleep = sleeps.append
        self.assertEqual(self.bot.wait_for(lambda frame: frame >= 1.5), 1.5)
        self.assertEqual(sleeps, [])

    def test_readiness_does_not_start_capture_at_deadline(self):
        self.device.shot = Mock(return_value="transition")
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)
        self.assertIsNone(self.bot.wait_for(lambda frame: frame == "map", limit=0.015))
        self.device.shot.assert_called_once_with()
        self.assertEqual(len(self.bot.readiness_timeout_ms), 1)

    def test_readiness_cancels_before_next_capture_when_plan_pauses_during_wait(self):
        self.device.shot = Mock(return_value="transition")

        def pause_during_wait(seconds):
            self.now += seconds
            s.write_json("plan.json", {**PLAN, "paused": True})

        self.bot._sleep = pause_during_wait
        with self.assertRaisesRegex(ControlChanged, "Plan paused or changed"):
            self.bot.wait_for(lambda frame: frame == "map", limit=0.1)
        self.device.shot.assert_called_once_with()
        self.assertEqual(self.device.taps, [])

    def test_failed_raw_capture_cannot_republish_expired_jpeg_quote(self):
        first, jpeg, raw, _, routes = self.prepare_jpeg_order_capture()
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            selected = self.bot.select_order(first, ROW["name"], MOB)
        self.assertIs(selected, jpeg)
        self.assertTrue(self.bot.is_current_frame(selected))
        self.now += 1.6
        self.device.shot.side_effect = OSError("capture interrupted")

        with self.assertRaisesRegex(OSError, "capture interrupted"):
            self.bot.shot()
        self.assertFalse(self.bot.is_current_frame(selected))
        with self.assertRaisesRegex(ControlChanged, "frame is missing or stale"):
            self.bot.tap(s.SEND, mutation=True, verified_frame=selected)
        self.assertNotIn(s.SEND, self.device.taps)
        self.assertNotIn("pending", self.journal())

        self.device.shot.side_effect = None
        self.device.shot.return_value = raw
        captured = self.bot.shot()
        self.assertIs(captured, raw)
        self.assertTrue(self.bot.is_current_frame(captured))

    def test_search_level_decrement_waits_for_a_new_authoritative_read(self):
        frames = iter([("search", 40), ("other", 39), ("search", 39)])
        self.bot.shot = lambda: next(frames)
        self.reader.screen = lambda frame: frame[0]
        self.reader.panel = lambda frame: [frame[1]]
        self.assertEqual(self.bot.step_down(40), 39)
        self.assertIsNone(self.bot.step_down(1))
        self.assertEqual(self.device.taps, [s.MINUS])

    def test_search_advances_only_the_same_filter_and_detects_count_change(self):
        origin = (1059, 1217)
        before = (40, origin, 2, 3)
        different_origin = (40, (1100, 1100), 3, 3)
        advanced = (40, origin, 3, 3)
        changed = (40, origin, 1, 2)
        self.reader.panel = lambda frame: frame
        self.reader.read = lambda frame, *box: []
        frames = [before, different_origin, advanced]

        def first_valid(predicate, limit):
            for candidate in frames:
                self.device.frame = candidate
                frame = self.bot.shot()
                if predicate(frame):
                    return frame
            return None

        self.bot.wait_for = first_valid
        self.device.frame = before
        self.bot.shot()
        self.assertEqual(self.bot.search_once(before, same_count=True), advanced)
        frames[:] = [changed]
        self.assertEqual(self.bot.search_once(advanced, same_count=True), changed)
        frames[:] = [advanced, before]
        self.device.frame = advanced
        self.bot.shot()
        self.assertIsNone(self.bot.search_once(advanced, same_count=True))
        frames[:] = [("unused", None, 0, 0)]
        self.assertIsNone(self.bot.search_once((40, None, None, None)))
        self.assertEqual(self.device.taps, [s.GO, s.GO, s.GO])

    def test_initial_search_accepts_count_or_explicitly_empty_result(self):
        start = (40, (1059, 1217), None, None)
        result = (40, start[1], 1, 7)
        self.reader.panel = lambda frame: frame
        self.reader.read = lambda frame, *box: []
        self.device.frame = start
        self.bot.shot()
        self.bot.wait_for = lambda predicate, limit: next((f for f in (start, result) if predicate(f)), None)
        self.assertEqual(self.bot.search_once(start), result)

        self.reader.read = lambda frame, *box: [("No suitable land tile", 700, 400)]
        self.bot.wait_for = lambda predicate, limit: start if predicate(start) else None
        self.bot.shot()
        self.assertEqual(self.bot.search_once(start), start)

        self.reader.read = lambda frame, *box: [("No suitable land tile nearby", 700, 400)]
        self.bot.shot()
        self.assertIsNone(self.bot.search_once(start))

    def test_native_search_does_not_tap_after_cursor_or_scope_changes(self):
        before = (40, FIXTURE_HOME, 2, 4)
        self.reader.panel = lambda frame: frame
        self.bot.wait_for = Mock(return_value=None)
        for changed in ((40, FIXTURE_HOME, 3, 4), (40, (318, 481), 2, 4), (40, FIXTURE_HOME, 2, 3)):
            self.device.frame = changed
            self.bot.shot()
            self.assertIsNone(self.bot.search_once(before, same_count=True))
        self.assertEqual(self.device.taps, [])
        self.bot.wait_for.assert_not_called()

    def test_outside_native_origin_recovers_only_through_verified_home(self):
        self.bot.local_home = FIXTURE_HOME
        self.bot.local_owner = "owner"
        self.bot.plan["local_search_radius"] = 15
        self.bot.low = 40
        outside = (40, (313, 461), None, None)
        inside = (40, (315, 479), None, None)
        result = (40, inside[1], 1, 3)
        self.reader.panel = lambda frame: frame
        self.bot.search_scene = lambda frame: "search"
        self.bot.leave_known_screen = Mock(return_value="map")
        self.bot.go_anchor = Mock(return_value=True)

        def open_verified_panel(level, *, frame):
            self.device.frame = inside
            self.bot.shot()
            return level

        self.bot.open_search = Mock(side_effect=open_verified_panel)
        self.bot.search_once = Mock(return_value=result)
        self.device.frame = outside
        self.bot.shot()
        self.assertEqual(self.bot.probe("current", 40), (40, 3))
        self.bot.go_anchor.assert_called_once_with("home", frame="map", owner="owner", expected_home=FIXTURE_HOME,
                                                   allow_neutral_map=True)
        self.bot.search_once.assert_called_once_with(inside)

        self.bot.go_anchor.return_value = False
        self.bot.search_once.reset_mock()
        self.device.frame = outside
        self.bot.shot()
        self.assertIsNone(self.bot.probe("current", 40))
        self.bot.search_once.assert_not_called()

    def test_local_sweep_anchors_before_opening_search_after_a_far_owned_fort(self):
        self.bot.local_owner, self.bot.local_home = "Owner", FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.bot.fort_map_base = (412, 389)
        self.bot.low = 40
        panel = (40, FIXTURE_HOME, None, None)
        self.reader.panel = lambda frame: frame
        actions = Mock()

        def verify_home(*args, **kwargs):
            self.device.frame = "owned settlement map"
            self.bot.shot()
            return True

        def open_at_home(level, *, frame):
            self.device.frame = panel
            self.bot.shot()
            return level

        self.bot.search_scene = Mock(return_value="map")
        self.bot.go_anchor = actions.home
        actions.home.side_effect = verify_home
        self.bot.open_search = actions.search
        actions.search.side_effect = open_at_home
        self.bot.search_once = Mock(return_value=(40, FIXTURE_HOME, 1, 3))
        self.device.frame = "map"
        self.bot.shot()

        actions.home.side_effect = None
        actions.home.return_value = False
        self.assertIsNone(self.bot.probe("current", 40))
        actions.search.assert_not_called()
        self.bot.search_once.assert_not_called()

        actions.reset_mock()
        actions.home.side_effect = verify_home
        self.assertEqual(self.bot.probe("current", 40), (40, 3))
        self.assertEqual(actions.mock_calls, [
            call.home("home", frame="map", owner="Owner", expected_home=FIXTURE_HOME, allow_neutral_map=True),
            call.search(40, frame="owned settlement map"),
        ])
        self.bot.search_once.assert_called_once_with(panel)
        self.assertIsNone(self.bot.fort_map_base)

        actions.reset_mock()
        self.bot.search_once.reset_mock()
        self.bot.fort_map_base = (412, 389)
        panel = (40, self.bot.fort_map_base, None, None)
        self.device.frame = "fort map"
        self.bot.shot()

        self.assertIsNone(self.bot.probe("current", 40))
        actions.home.assert_called_once()
        actions.search.assert_called_once()
        self.bot.search_once.assert_not_called()
        self.assertEqual(self.bot.fort_map_base, (412, 389))

    def test_candidate_budget_wraps_once_and_skips_occupied_target(self):
        start = (40, (1059, 1217), 3, 3)
        coordinates = {1: (110, 220), 2: (120, 240), 3: (130, 260)}
        self.bot.journal["marches"] = [{"commander": "Other", "coordinates": list(coordinates[1]), "eta_at": self.now + 60}]
        self.device.frame = start
        self.reader.card = lambda frame: (40, coordinates[frame[2]], "Marshal")
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        searches = []

        def advance(panel, *, same_count):
            self.assertTrue(same_count)
            searches.append(panel[2])
            self.device.frame = (*panel[:2], panel[2] % panel[3] + 1, panel[3])
            return self.bot.shot()

        self.bot.search_once = advance
        results = list(self.bot.search_candidates("home", start, set()))
        self.assertEqual([row[1] for row in results], [coordinates[3], coordinates[2]])
        self.assertEqual(searches, [3, 1])
        self.assertEqual(self.device.taps, [s.MOB] * 3)

    def test_completion_deadline_cannot_restart_a_focused_two_result_search(self):
        s.write_json("plan.json", {**PLAN, "selection": {"max_concurrent": 2}})
        self.bot.reload()
        first = (40, FIXTURE_HOME, 1, 2)
        second = (*first[:2], 2, first[3])
        cards = {"card 1": MOB, "card 2": (40, (121, 340), "Marshal")}
        panels = {"panel 1": first, "panel 2": second}
        self.bot.journal["marches"] = [{"commander": "Other", "coordinates": [30, 40],
                                        "attempted_at": self.now, "eta_at": self.now + 190,
                                        "binding": self.bot.binding}]
        self.reader.panel = lambda frame: panels.get(frame, (None, None, None, None))
        self.reader.card = cards.get
        self.reader.screen = lambda frame: "search" if frame in panels else "map"
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.device.frame = "panel 1"
        self.bot.shot()
        reopened = []
        device_tap = self.device.tap

        def tap(x, y):
            device_tap(x, y)
            if (x, y) == s.MOB:
                self.device.frame = self.device.frame.replace("panel", "card")
                self.now += 7
            if (x, y) == s.GO:
                self.device.frame = "panel 2"

        def open_search(level, *, frame, expected_origin):
            self.assertEqual((level, expected_origin), first[:2])
            self.assertEqual(frame, "card 1")
            reopened.append(frame)
            self.device.frame = "panel 1"
            self.bot.shot()
            return level

        self.device.tap = tap
        self.bot.open_search = open_search
        self.bot.wait_for = lambda predicate, limit: frame if predicate(frame := self.bot.shot()) else None
        self.bot.candidates = lambda rules: self.bot.search_candidates("current", first, set())
        self.bot.try_send = Mock(side_effect=["skip", "pending"])
        self.bot.cycle()
        self.assertEqual([entry.args[0] for entry in self.bot.try_send.call_args_list], list(cards.values()))
        self.assertEqual(reopened, ["card 1"])
        self.assertEqual(self.device.taps, [s.MOB, s.GO, s.MOB])
        self.assertEqual(self.bot.search_remaining, 0)
        self.assertEqual(len(self.bot.journal["marches"]), 1)

    @unittest.skipUnless(os.getenv("RTW_LIMIT_SEARCH_FIXTURES"), "limit trial frames were not supplied")
    def test_saved_limit_trial_reopens_same_scope_and_first_card_three_times(self):
        root = Path(os.environ["RTW_LIMIT_SEARCH_FIXTURES"])
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)

        def frame(index):
            return s.recognition_frame(s.cv2.imread(str(root / f"frame-{index:02d}.jpg")), 1920)

        scopes = [reader.panel(frame(index)) for index in (2, 8, 16)]
        cards = [reader.card(frame(index)) for index in (4, 11, 19)]
        self.assertEqual(scopes, [(40, (563, 940), 1, 2)] * 3)
        self.assertEqual(cards, [(40, (565, 942), "Snaga Thrak")] * 3)

    def test_reused_result_advances_without_reopening_a_reserved_destination(self):
        occupied_scope = (40, FIXTURE_HOME, 1, 2)
        next_scope = (40, occupied_scope[1], 2, 2)
        reserved = (110, 220)
        self.bot.search_targets[occupied_scope] = (reserved, self.now)
        self.bot.journal["pending"] = {"coordinates": list(reserved)}
        self.assertTrue(self.bot.search_target_blocked(reserved))
        self.bot.journal["marches"] = [{"commander": "Other", "coordinates": list(reserved), "eta_at": self.now + 60}]
        self.bot.journal["pending"] = None
        opened, advanced = [], []

        def open_candidate(scope):
            opened.append(scope)
            return MOB

        def advance(scope):
            advanced.append(scope)
            return scope

        self.bot.open_search_candidate = open_candidate
        self.bot.restore_search_index = advance
        self.assertEqual(list(self.bot.search_candidates("current", occupied_scope, set())), [MOB])
        self.assertEqual(advanced, [next_scope])
        self.assertEqual(opened, [next_scope])
        self.assertEqual(self.bot.reused_search_skips, 1)
        self.bot.journal["marches"] = []
        self.assertFalse(self.bot.search_target_blocked(reserved))
        self.assertEqual(list(self.bot.search_candidates("current", occupied_scope, set())), [MOB])
        self.assertEqual(opened[1], occupied_scope)

    def test_a_repeated_physical_mob_does_not_hide_a_later_distinct_result(self):
        other = (40, (121, 341), "Swan Knight")
        self.bot.open_search_candidate = Mock(side_effect=(MOB, MOB, other))
        self.bot.restore_search_index = Mock(side_effect=lambda scope: scope)
        cursor = (40, FIXTURE_HOME, 1, 3)
        self.assertEqual(list(self.bot.search_candidates("current", cursor, set())), [MOB, other])
        self.assertEqual([call.args[0][2] for call in self.bot.restore_search_index.call_args_list], [2, 3])
        self.assertEqual(self.bot.search_remaining, 0)
        self.assertEqual(self.bot.reused_search_skips, 1)
        self.assertEqual(self.device.taps, [])

    def test_due_report_observation_does_not_restart_native_search(self):
        first = (40, FIXTURE_HOME, 1, 2)
        second = (40, FIXTURE_HOME, 2, 2)
        candidates = {first: MOB, second: (40, (121, 340), "Marshal")}
        order = {"commander": "Balin", "coordinates": [119, 340],
                 "attempted_at": TIME - 30, "eta_at": TIME + 60, "binding": self.bot.binding}
        self.bot.journal["marches"] = [order]
        self.bot.completion_polls[order["attempted_at"]] = TIME + 3
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.reader.panel = lambda frame: frame
        self.bot.open_search_candidate = Mock(side_effect=lambda scope: candidates[scope])
        self.bot.restore_search_index = Mock(return_value=second)
        self.bot.open_search = Mock(side_effect=AssertionError("native search was reopened"))
        self.device.frame = first
        self.bot.shot()

        cursor = self.bot.search_candidates("current", first, set())
        self.assertEqual(next(cursor), MOB)
        self.now += 4
        self.bot.shot()
        self.assertEqual(list(cursor), [candidates[second]])
        self.bot.restore_search_index.assert_called_once_with(second)
        self.assertEqual([call.args for call in self.bot.open_search_candidate.call_args_list], [(first,), (second,)])
        self.reader.current_sweep_finished.assert_called()
        self.bot.open_search.assert_not_called()

    def test_due_return_reveals_search_overlaid_rail_only_once_on_new_badge(self):
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 100,
                 "report_badge_before": 27, "shortcut_portrait": [50] * 75}
        self.bot.save_journal(None, [], marches=[order])
        self.reader.report_badge = lambda frame: 27 if frame == "search outbound" else 30
        self.reader.screen = lambda frame: "search" if frame.startswith("search ") else "map"
        self.reader.matching_return_shortcut = Mock(side_effect=lambda frame, _: 445 if frame == "map" else None)
        self.reader.current_sweep_finished = lambda frame, pending: frame == "exact return" and pending == order
        self.reader.march_rail_activity = lambda _: ((445, 24, "returning_victory"),)
        self.bot.check_reports = Mock(return_value=True)
        original_tap = self.device.tap

        def tap(x, y):
            original_tap(x, y)
            if (x, y) == s.pt(900, 560):
                self.device.frame = "map"
            elif (x, y) == s.pt(58, 445):
                self.device.frame = "exact return"

        self.device.tap = tap
        self.now, self.device.frame = TIME + 99, "search outbound"
        self.bot.shot()
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.assertEqual(self.device.taps, [s.SEND])

        self.now, self.device.frame = TIME + 102, "search return"
        self.bot.shot()
        with patch.object(self.bot, "workflow_checkpoint", side_effect=s.WorkflowRecheck("verify after idle")):
            with self.assertRaises(s.WorkflowRecheck):
                self.bot.check_due_report(order, quick=True)
        self.assertNotIn(order["attempted_at"], self.bot.return_rail_reveals)
        self.assertEqual(self.device.taps, [s.SEND])

        self.now += 3
        self.bot.shot()
        self.assertTrue(self.bot.check_due_report(order, quick=True))
        exact = self.bot.check_reports.call_args.args[0]
        self.assertEqual((exact["commander"], exact["coordinates"]), (order["commander"], order["coordinates"]))
        self.assertIn(order["attempted_at"], self.bot.return_rail_reveals)
        self.assertEqual(self.device.taps, [s.SEND, s.pt(900, 560), s.pt(58, 445)])

        self.now, self.device.frame = TIME + 108, "search return"
        self.bot.shot()
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.bot.check_reports.assert_called_once()
        self.assertEqual(len(self.device.taps), 3)

    def test_search_retry_stays_asleep_between_unmatched_completion_polls(self):
        order = {"commander": "Balin", "attempted_at": TIME - 30, "eta_at": TIME + 60, "binding": self.bot.binding}
        self.bot.journal["marches"] = [order]
        self.bot.completion_polls[order["attempted_at"]] = TIME + 3
        self.bot.check_reports = Mock(side_effect=AssertionError("no current sweep completion"))
        self.device.frame = "initial"
        self.bot.shot()
        self.device.frame = "fresh"
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)

        self.bot.wait_after_search(10)

        self.assertEqual(self.now, TIME + 10)
        self.assertEqual([call.args[0] for call in self.reader.current_sweep_finished.call_args_list], ["fresh"] * 3)
        self.bot.check_reports.assert_not_called()
        self.assertEqual(self.device.taps, [])

    def test_empty_search_retains_its_retry_time_across_read_only_watchdog_wakes(self):
        self.device.shot = Mock(return_value="map")
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)
        self.bot.observe_event = Mock()

        self.bot.wait_after_search(60)

        self.assertEqual(self.now, TIME + 60)
        self.assertEqual(self.device.shot.call_count, 5)
        self.assertEqual([entry.args[0] for entry in self.bot.observe_event.call_args_list].count("workflow_refresh"), 5)
        self.assertEqual(self.device.taps, [])

    def test_empty_search_retry_yields_to_maintenance_at_its_verified_due_time(self):
        self.device.shot = Mock(return_value="map")
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)
        self.bot.next_maintenance_check = TIME + 14

        self.bot.wait_after_search(60)

        self.assertEqual(self.now, TIME + 14)
        self.device.shot.assert_called_once()
        self.assertEqual(self.device.taps, [])

    def test_due_native_maintenance_preempts_new_fort_survey_during_empty_search(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN

        plan = {**PLAN, "session_id": "native-timer", "forts": {"enabled": True},
                "levy": {"enabled": True, "double_with_gems": True},
                "apothecary": {**MAINTENANCE_PLAN["apothecary"], "speedups": {"enabled": False}}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.observer = Mock()
        self.bot.to_map = Mock(side_effect=AssertionError("due timer should run before fort navigation"))
        driver = RoutingMaintenanceDriver(self, {("levy", None): None, ("heal", None): None}, {})
        driver.one_visit_per_cycle = True
        self.bot.maintenance_driver = driver
        schedule = self.bot.maintenance.updated_schedule(plan["session_id"], self.bot.revision, "levy",
                                                         None, TIME + 1, "native timer", native_deadline=True)
        self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})
        self.assertFalse(self.bot.due_scheduled_maintenance())
        self.now += 2
        self.bot.report = Mock()
        self.assertFalse(self.bot.observe_forts_when_idle())
        self.assertFalse(self.bot.idle_maintenance())

        self.assertEqual(driver.observations, [("levy", None)])
        self.bot.to_map.assert_not_called()
        self.assertEqual(self.device.taps, [])
        self.assertFalse(self.bot.due_scheduled_maintenance())

    def test_full_army_and_expired_recall_timers_do_not_starve_fort_search(self):
        plan = {**PLAN, "session_id": "native-timer", "forts": {"enabled": True},
                "selection": {"include": ["Isildur"]},
                "recall_speedups": {"enabled": True},
                "levy": {"enabled": True}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.observer = Mock()
        self.bot.to_map = Mock(return_value=None)
        driver = RoutingMaintenanceDriver(
            self, {("refill", "isildur"): None, ("recall_speedup", "balin"): None, ("levy", None): None}, {})
        driver.native_refill = True
        self.bot.maintenance_driver = driver

        def record(kind, subject, reason, **kwargs):
            schedule = self.bot.maintenance.updated_schedule(
                plan["session_id"], self.bot.revision, kind, subject, TIME - 5, reason, **kwargs)
            self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})

        record("refill", "isildur", "army already at full command", full_troops=6000)
        record("recall_speedup", "balin", "could not verify this returning commander and route")
        self.assertFalse(self.bot.due_scheduled_maintenance())
        self.bot.observe_forts_when_idle()
        self.bot.to_map.assert_called_once()
        self.assertEqual(driver.observations, [])

        record("levy", None, "native levy timer elapsed", native_deadline=True)
        self.assertTrue(self.bot.due_scheduled_maintenance())
        self.assertFalse(self.bot.observe_forts_when_idle())
        self.bot.to_map.assert_called_once()

    def test_due_optional_poll_does_not_delay_the_first_owned_fort_survey(self):
        plan = {**PLAN, "session_id": "fort-home-empty", "forts": {"enabled": True}, "levy": {"enabled": True}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.observer = Mock()
        driver = RoutingMaintenanceDriver(self, {("levy", None): None}, {})
        self.bot.maintenance_driver = driver
        self.bot.open_owned_fort_list = Mock(return_value=None)
        self.bot.retain_decision_evidence = Mock()

        schedule = self.bot.maintenance.updated_schedule(
            plan["session_id"], self.bot.revision, "levy", None, TIME - 5, "retry after unreadable menu")
        self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})
        self.assertTrue(self.bot.due_scheduled_maintenance())
        self.bot.observe_forts_when_idle()
        self.bot.open_owned_fort_list.assert_called_once()

        self.bot.open_owned_fort_list.reset_mock()
        schedule = self.bot.maintenance.updated_schedule(
            plan["session_id"], self.bot.revision, "levy", None, TIME - 5, "levy available", native_deadline=True)
        self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})
        self.assertFalse(self.bot.observe_forts_when_idle())
        self.bot.open_owned_fort_list.assert_not_called()

    def test_empty_search_rechecks_an_unsurveyed_owned_fort_at_the_workflow_wake(self):
        self.bot.plan["forts"] = {"enabled": True}
        self.bot.observer = Mock()
        self.bot.fort_catalog = {"revision": self.bot.revision,
                                 "visible_forts": [{"base": (319, 480), "access": "owned"}], "surveys": []}
        self.device.shot = Mock(return_value="map")
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)

        self.bot.wait_after_search(60)

        self.assertEqual(self.now, TIME + 10)
        self.device.shot.assert_called_once()
        self.assertEqual(self.device.taps, [])

    def test_empty_search_retry_yields_on_a_fresh_exact_return_before_the_quoted_eta(self):
        order = {"commander": "Balin", "attempted_at": TIME - 30, "eta_at": TIME + 60, "binding": self.bot.binding}
        self.bot.journal["marches"] = [order]
        self.bot.completion_polls[order["attempted_at"]] = TIME + 30
        self.device.shot = Mock(return_value="map")
        self.bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)
        self.reader.current_sweep_finished = Mock(side_effect=lambda frame, march: frame == "map" and march == order)

        self.bot.wait_after_search(60)

        self.assertEqual(self.now, TIME + 10)
        self.device.shot.assert_called_once()
        self.reader.current_sweep_finished.assert_called_once_with("map", order)
        self.assertEqual(self.device.taps, [])

    def test_depleted_native_results_allow_fort_survey_but_unverified_results_do_not(self):
        self.bot.observe_forts_when_idle = Mock(return_value=True)
        self.bot.idle_maintenance = Mock(return_value=True)

        def native_results(rules):
            self.bot.search_observed_results = True
            self.bot.search_remaining = 0
            return iter(())

        self.bot.candidates = Mock(side_effect=native_results)
        self.bot.cycle()
        self.bot.observe_forts_when_idle.assert_called_once()
        self.bot.idle_maintenance.assert_not_called()

        def unverified_results(rules):
            self.bot.search_observed_results = True
            self.bot.search_remaining = 0
            self.bot.search_issue = "one or more search results could not be verified"
            return iter(())

        self.bot.candidates.side_effect = unverified_results
        self.bot.cycle()
        self.bot.observe_forts_when_idle.assert_called_once()
        self.bot.idle_maintenance.assert_called_once()

    def test_unresolved_home_query_allows_independent_owned_fort_work(self):
        self.bot.observe_forts_when_idle = Mock(return_value=True)
        self.bot.idle_maintenance = Mock(return_value=True)

        def unreadable_query(rules):
            self.bot.search_issue = "search scope or result unreadable"
            return iter(())

        self.bot.candidates = Mock(side_effect=unreadable_query)
        self.bot.cycle()
        self.bot.observe_forts_when_idle.assert_called_once()
        self.bot.idle_maintenance.assert_not_called()
        self.assertFalse(self.bot.search_observed_empty)

    def test_a_verified_maintenance_receipt_gives_navigation_a_fresh_progress_deadline(self):
        self.bot.run_context = {"mode": "continuous"}
        self.bot.maintenance.data["receipts"].append({"at": self.now})
        with self.bot.watch_screen("maintenance", 14):
            self.now += 9
            self.bot.last_game_input = self.now
            self.now += 2
            self.assertLess(self.bot.workflow_yield_at(), self.now)
            self.bot.observe_maintenance("training", "upper_left", "maintenance verified")
            self.bot.workflow_checkpoint()
            self.assertGreaterEqual(self.bot.watch_phase["deadline"], self.now + 10)
            self.now += 5
            self.bot.workflow_checkpoint()

    def test_empty_search_retry_survives_a_maintenance_watchdog_yield(self):
        def empty_search(rules):
            self.bot.search_observed_empty = True
            return iter(())

        self.bot.candidates = Mock(side_effect=empty_search)
        self.bot.idle_maintenance = Mock(side_effect=[s.WorkflowRecheck("maintenance stalled"), False])
        self.bot.wait_after_search = Mock()

        with self.assertRaisesRegex(s.WorkflowRecheck, "maintenance stalled"):
            self.bot.cycle()
        self.now += 12
        self.bot.cycle()

        self.bot.candidates.assert_called_once()
        self.bot.wait_after_search.assert_called_once_with(48)
        self.assertEqual(self.device.taps, [])

    def test_empty_search_retry_wakes_for_a_fresh_native_result_scope(self):
        def empty_search(rules):
            self.bot.search_observed_empty = True
            self.bot.empty_search_scopes[(FIXTURE_HOME, 45)] = self.now
            return iter(())

        self.bot.candidates = Mock(side_effect=empty_search)
        self.bot.idle_maintenance = Mock(return_value=True)
        self.bot.cycle()

        result = (40, FIXTURE_HOME, 1, 2)
        self.device.frame = "search"
        self.reader.panel = Mock(return_value=result)
        self.bot.wait_after_search(60)

        self.assertEqual(self.now, TIME + 10)
        self.assertEqual(self.bot.workflow_search_result, result)
        self.assertNotIn((FIXTURE_HOME, 45), self.bot.empty_search_scopes)
        self.assertEqual(self.device.taps, [])

    def test_empty_search_retry_keeps_unverified_native_results_deferred(self):
        self.bot.empty_search_due_at = TIME + 60
        self.bot.local_home = FIXTURE_HOME
        self.device.frame = "search"
        self.bot.shot()
        self.reader.panel = Mock()
        for scope in ((40, FIXTURE_HOME, 0, 2), (40, FIXTURE_HOME, 3, 2),
                      (46, FIXTURE_HOME, 1, 2), (40, (700, 800), 1, 2)):
            with self.subTest(scope=scope):
                self.reader.panel.return_value = scope
                self.assertFalse(self.bot.wake_for_native_search())
                self.assertEqual(self.bot.empty_search_due_at, TIME + 60)
                self.assertIsNone(self.bot.workflow_search_result)

    def test_an_edited_plan_can_search_before_an_empty_scope_retry(self):
        def empty_search(rules):
            self.bot.search_observed_empty = True
            return iter(())

        self.bot.candidates = Mock(side_effect=empty_search)
        self.bot.idle_maintenance = Mock(return_value=True)
        self.bot.cycle()

        self.now += 6
        s.write_json("plan.json", {**PLAN, "plan_id": "new target rules"})
        self.bot.cycle()

        self.assertEqual(self.bot.candidates.call_count, 2)
        self.assertEqual(self.device.taps, [])

    def test_search_handoff_waits_for_focus_in_the_exact_result_scope(self):
        scope = (40, (1059, 1217), 2, 4)
        other_scope = (40, (1059, 1217), 3, 4)
        initial, wrong_focus, exact_focus = (scope, False, None), (other_scope, True, None), (scope, True, None)
        wrong_card, exact_card = (scope, False, (45, (2, 3), "Wrong")), (scope, False, MOB)
        self.reader.panel = Mock(side_effect=lambda frame: frame[0])
        self.reader.search_focus_ready = lambda frame: frame[1]
        self.reader.card = Mock(side_effect=lambda frame: frame[2])
        self.device.frame = initial
        frames = iter([(wrong_focus, exact_focus), (wrong_card, exact_card)])

        def ready(predicate, limit):
            for frame in next(frames):
                self.device.frame = frame
                if predicate(self.bot.shot()):
                    return frame
            return None

        self.bot.wait_for = ready
        self.assertEqual(self.bot.open_search_candidate(scope), MOB)
        self.assertEqual(self.device.taps, [s.MOB])
        self.assertEqual([call.args[0] for call in self.reader.panel.call_args_list], [wrong_focus, exact_focus])
        self.assertEqual([call.args[0] for call in self.reader.card.call_args_list], [wrong_card, exact_card])

    def test_unreadable_card_is_not_tapped_again_and_native_search_advances(self):
        first = (40, FIXTURE_HOME, 1, 2)
        second = (*first[:2], 2, 2)
        self.device.frame = first
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.reader.card = lambda frame: MOB if frame == second else None
        device_tap = self.device.tap

        def tap(*at):
            device_tap(*at)
            if at == s.GO:
                self.device.frame = second

        self.device.tap = tap
        self.bot.open_search = Mock(side_effect=AssertionError("verified native cursor must not reopen"))
        self.bot.wait_for = lambda predicate, limit: frame if predicate(frame := self.bot.shot()) else None
        self.assertEqual(list(self.bot.search_candidates("current", first, set())), [MOB])
        self.assertEqual(self.device.taps, [s.MOB, s.GO, s.MOB])
        self.bot.open_search.assert_not_called()

    def test_visible_route_skips_the_search_result_without_opening_its_card(self):
        occupied = (40, FIXTURE_HOME, 1, 2)
        available = (40, occupied[1], 2, 2)
        self.reader.panel = lambda frame: frame[0]
        self.reader.search_focus_ready = lambda frame: True
        self.reader.visible_route_at = lambda frame, point: frame[0] == occupied and point == s.MOB
        self.device.frame = (occupied, None)
        actual_open_candidate = self.bot.open_search_candidate
        self.bot.open_search_candidate = lambda result: (
            actual_open_candidate(result) if result == occupied else MOB)
        advances = []
        self.bot.restore_search_index = lambda result: advances.append(result) or result

        self.assertEqual(list(self.bot.search_candidates("current", occupied, set())), [MOB])
        self.assertEqual(advances, [available])
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.bot.visible_march_skips, 1)

    def test_shifted_card_matches_occupied_draw_coordinate_and_goes_to_the_next_mob(self):
        origin, occupied = (573, 922), (572, 921)
        first, second = (45, origin, 1, 2), (45, origin, 2, 2)
        self.device.frame = first
        self.reader.panel = lambda frame: frame
        self.reader.card = lambda frame: MOB if frame == second else None
        self.reader.search_focus_ready = lambda frame: True
        self.reader.shifted_mob_coordinates = lambda frame: occupied if frame == "left-card" else None
        self.bot.journal["marches"] = [{"binding": self.bot.binding, "commander": "Isildur",
                                          "coordinates": list(occupied), "engaged_until": self.now + 215}]
        tap = self.device.tap

        def restore(scope):
            self.assertEqual(scope, second)
            self.device.frame = second
            self.bot.shot()
            return second

        def update_after_tap(*point):
            tap(*point)
            self.device.frame = "left-card" if self.device.frame == first else second

        def wait_for(predicate, limit):
            frame = self.bot.shot()
            return frame if predicate(frame) else None

        self.bot.restore_search_index = restore
        self.device.tap = update_after_tap
        self.bot.wait_for = wait_for
        self.assertEqual(list(self.bot.search_candidates("current", first, set())), [MOB])
        self.assertEqual(self.bot.search_targets.get(first, (None,))[0], occupied)
        self.assertEqual(self.device.taps, [s.MOB, s.MOB])
        self.assertEqual(self.bot.occupied_search_skips, 1)
        self.assertNotIn(first, self.bot.unreadable_search_targets)
        self.device.frame = first
        self.bot.shot()
        self.assertEqual(list(self.bot.search_candidates("current", first, set())), [MOB])
        self.assertEqual(self.device.taps, [s.MOB, s.MOB, s.MOB])

    def test_route_requires_a_spaced_endpoint_rather_than_a_crossing_or_border(self):
        origin = (640, 360)
        point = (origin[0] / 1280, origin[1] / 720)

        def scene(color, offsets, y=0):
            frame = np.zeros((720, 1280, 3), dtype=np.uint8)
            for offset in offsets:
                x = origin[0] + offset
                row = origin[1] + y
                arrow = np.array([[x - 5, row], [x + 5, row - 3], [x + 3, row], [x + 5, row + 3]])
                s.cv2.fillPoly(frame, [arrow], color)
            return frame

        incoming = range(19, 120, 25)
        for color in ((167, 225, 50), (45, 54, 232), (255, 160, 35), (185, 38, 228)):
            with self.subTest(color=color):
                self.assertTrue(s.Reader.visible_route_at(scene(color, incoming), point))
                self.assertFalse(s.Reader.visible_route_at(scene(color, [*incoming, -18, -43, -68, -93]), point))
                self.assertFalse(s.Reader.visible_route_at(scene(color, incoming, y=28), point))
        border = scene((255, 160, 35), [])
        s.cv2.line(border, (650, 360), (785, 360), (255, 160, 35), 4)
        self.assertFalse(s.Reader.visible_route_at(border, point))

    def test_missing_card_refocuses_same_index_once_before_advancing(self):
        observed = (40, (1059, 1217), 1, 1)
        attempted = []
        self.device.frame = observed
        self.bot.shot()
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame

        def open_candidate(current):
            attempted.append(current)
            return MOB if len(attempted) == 2 else None

        self.bot.open_search_candidate = open_candidate
        self.bot.restore_search_index = Mock()
        self.assertEqual(list(self.bot.search_candidates("home", observed, set())), [MOB])
        self.assertEqual(attempted, [observed, observed])
        self.bot.restore_search_index.assert_not_called()

    def test_missing_focus_marker_does_not_start_a_second_wait(self):
        observed = (40, FIXTURE_HOME, 1, 1)
        self.device.frame = observed
        self.bot.shot()
        self.reader.panel = lambda frame: frame
        self.reader.search_focus_ready = Mock(return_value=False)
        self.bot.wait_for = Mock(return_value=None)
        self.assertEqual(list(self.bot.search_candidates("current", observed, set())), [])
        self.bot.wait_for.assert_called_once()
        self.assertEqual(self.device.taps, [])

    def test_army_back_preserves_restored_native_cursor_without_reopening_search(self):
        first = (40, FIXTURE_HOME, 1, 3)
        second = (40, FIXTURE_HOME, 2, 3)
        self.device.shot = Mock(side_effect=["army", first, second])
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search" if isinstance(frame, tuple) else frame
        self.bot.is_army_screen = lambda frame: frame == "army"
        self.bot.open_search_panel = Mock(side_effect=AssertionError("native search was already restored"))
        army = self.bot.shot()
        self.assertEqual(self.bot.leave_army_search(army), first)
        self.assertEqual(self.bot.restore_search_index(second), second)
        self.assertEqual(self.device.taps, [s.BACK, s.GO])
        self.assertEqual(self.device.shot.call_count, 3)

    def test_army_back_waits_past_visible_order_footer_without_repeating_back(self):
        army, fading, settled = "armies", "closing footer", "map"
        frames = iter((army, fading, settled))

        def capture():
            self.now += 1.5
            return next(frames)

        self.device.shot = Mock(side_effect=capture)
        self.reader.army_order_footer_visible = Mock(side_effect=lambda frame: frame == fading)
        self.bot.search_scene = Mock(side_effect=lambda frame: frame)

        self.assertEqual(self.bot.leave_army_search(self.bot.shot()), settled)
        self.bot.search_scene.assert_called_once_with(settled)
        self.assertEqual(self.device.taps, [s.BACK])
        self.assertEqual(self.device.shot.call_count, 3)

    def test_army_back_stops_at_deadline_if_order_footer_does_not_close(self):
        frames = iter(("armies", "closing footer", "closing footer"))

        def capture():
            self.now += 2.5
            return next(frames)

        self.device.shot = Mock(side_effect=capture)
        self.reader.army_order_footer_visible = Mock(return_value=True)
        self.bot.search_scene = Mock()

        self.assertIsNone(self.bot.leave_army_search(self.bot.shot()))
        self.bot.search_scene.assert_not_called()
        self.assertEqual(self.device.taps, [s.BACK])
        self.assertEqual(self.device.shot.call_count, 3)

    def test_card_reopen_reports_changed_origin_without_searching_or_panning(self):
        first = (40, (1059, 1217), 1, 3)
        new_origin = (1065, 1200)
        new_scope = (40, new_origin, None, None)
        self.device.frame = new_scope
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.bot.open_search_candidate = Mock(return_value=MOB)
        self.bot.search_once = Mock()
        candidates = self.bot.search_candidates("current", first, set())
        self.assertEqual(next(candidates), MOB)
        with self.assertRaises(StopIteration) as stopped:
            next(candidates)
        self.assertEqual(stopped.exception.value,
                         "native search changed from level 40 at (1059, 1217) to level 40 at (1065, 1200)")
        self.assertEqual(self.bot.search_remaining, 2)
        self.bot.open_search_candidate.assert_called_once_with(first)
        self.bot.search_once.assert_not_called()
        self.assertEqual(self.bot.map_pans, 0)
        self.assertEqual(self.device.taps, [])

    def test_reopened_wrong_origin_refuses_to_adjust_the_filter(self):
        self.device.frame = "map"
        scope = (40, FIXTURE_HOME, 3, 4)
        wrong_panel = (35, (575, 938), None, None)
        self.reader.find_text = lambda frame, *args: (214, 80) if frame == "menu" else None
        self.reader.screen = lambda frame: "search" if frame == wrong_panel else frame
        self.reader.panel = lambda frame: frame
        self.device.shot = Mock(side_effect=["map", "menu", wrong_panel])
        self.bot.set_search_level = Mock(side_effect=AssertionError("wrong origin cannot adjust the filter"))
        self.assertIsNone(self.bot.restore_search_index(scope))
        self.assertEqual(self.device.taps, [s.SEARCH, s.MOBS])
        self.assertEqual(self.bot.search_cursor_issue,
                         "native search changed from level 40 at (315, 480) to level 35 at (575, 938)")

    def test_current_search_candidate_is_yielded_before_moving_to_a_higher_prior_anchor(self):
        self.bot.top_seen = 45
        checked = []

        def probe(anchor, highest):
            checked.append(anchor)
            self.bot.search_result = (40, (1059, 1217), 1, 3)
            return 40, 3

        self.bot.probe = probe
        self.bot.search_candidates = lambda anchor, first, visited: iter([MOB])
        self.assertEqual(next(self.bot.find(45)), MOB)
        self.assertEqual(checked, ["current"])

    def test_one_spot_search_uses_first_productive_anchor_without_reopening_it(self):
        self.bot.top_seen = 45
        self.bot.cfg["spots_to_compare"] = 1
        self.bot.anchors = lambda: ["current", "home", "east1"]
        checked = []

        def probe(anchor, highest):
            checked.append(anchor)
            if anchor == "home":
                self.bot.search_result = (40, FIXTURE_HOME, 1, 3)
                return 40, 3
            return None

        self.bot.probe = probe
        self.bot.search_candidates = lambda anchor, first, visited: iter([MOB])
        self.assertEqual(next(self.bot.find(45)), MOB)
        self.assertEqual(checked, ["current", "home"])

    def test_folded_map_on_selected_land_does_not_tap_map_center_or_march(self):
        self.device.frame = "map"
        self.bot.to_map = lambda: "map"
        self.reader.map_selection = lambda frame: ("land", (570, 933))
        self.assertFalse(self.bot.go_anchor("home"))
        self.assertEqual(self.device.taps, [])

    def test_recognized_castle_shortcut_requires_the_owned_settlement_after_tap(self):
        self.reader.screen = lambda frame, **_: "map"
        self.reader.map_selection = lambda frame: ("settlement", FIXTURE_HOME) if frame == "home" else ("neutral", None)
        self.reader.castle_icon = lambda frame: frame == "map"
        self.device.frame = "map"
        initial = self.bot.shot()
        self.bot.wait_for = lambda predicate, limit: predicate("home") and "home"
        self.assertTrue(self.bot.go_anchor("home", frame=initial))
        self.assertEqual(self.device.taps, [s.CASTLE])
        self.bot.wait_for = lambda predicate, limit: None
        self.device.frame = "map"
        self.assertFalse(self.bot.go_anchor("home", frame=self.bot.shot()))
        self.assertEqual(self.device.taps, [s.CASTLE, s.CASTLE])

    def test_home_shortcut_allows_neutral_map_only_for_fresh_native_search(self):
        self.bot.recover_native_map = lambda frame: frame
        self.bot.search_scene = lambda frame: "map"
        self.reader.castle_icon = lambda frame: frame == "far map"
        self.reader.world_map_menu_visible = lambda frame: frame != "unsettled"
        self.reader.map_selection = lambda frame: (
            ("settlement", (1, 1)) if frame == "wrong settlement" else ("neutral", None))
        for next_screen, allow_neutral, accepted in (
            ("centered map", True, True), ("centered map", False, False),
            ("unsettled", True, False), ("wrong settlement", True, False),
        ):
            with self.subTest(next_screen=next_screen, allow_neutral=allow_neutral):
                self.device.taps.clear()
                self.device.frame = "far map"
                first = self.bot.shot()

                def wait_after_home_shortcut(predicate, limit):
                    self.device.frame = next_screen
                    frame = self.bot.shot()
                    return frame if predicate(frame) else None

                self.bot.wait_for = wait_after_home_shortcut
                self.assertEqual(self.bot.recover_owned_overworld(
                    "Owner", FIXTURE_HOME, frame=first, allow_neutral_map=allow_neutral),
                    next_screen if accepted else None)
                self.assertEqual(self.device.taps, [s.CASTLE])

    def test_centered_maintenance_home_requires_exact_label_and_selected_coordinates(self):
        self.reader.screen = lambda frame, **_: "map"
        self.reader.world_map_menu_visible = lambda frame: True
        self.reader.castle_icon = lambda frame: False
        self.reader.centered_settlement_label = lambda frame, owner: (746, 195) if owner == "Home" else None
        self.reader.map_selection = lambda frame: ("settlement", frame) if isinstance(frame, tuple) else ("neutral", None)

        for owner, destination, eligible in (("Other", FIXTURE_HOME, False),
                                             ("Home", (570, 933), False),
                                             ("Home", FIXTURE_HOME, True)):
            with self.subTest(owner=owner, destination=destination):
                self.device.frame = "map"
                self.device.taps.clear()
                frame = self.bot.shot()

                def wait_for_selection(predicate, limit):
                    self.device.frame = destination
                    selected = self.bot.shot()
                    return selected if predicate(selected) else None

                self.bot.wait_for = wait_for_selection
                self.assertEqual(self.bot.go_anchor("home", frame=frame, owner=owner,
                                                    expected_home=FIXTURE_HOME), eligible)
                self.assertEqual(self.device.taps, [s.pt(746, 285)] if owner == "Home" else [])

    def test_home_search_uses_native_search_and_validates_origin_from_land_or_neutral_map(self):
        for state, origin, expected in (
            ("land", FIXTURE_HOME, 40),
            ("neutral", FIXTURE_HOME, 40),
            ("land", (570, 933), None),
            ("land", None, None),
        ):
            with self.subTest(state=state, origin=origin):
                bot = self.make_bot()
                bot.home_coordinates = None
                self.reader.map_selection = lambda frame: (state, (570, 933) if state == "land" else None)
                self.device.frame = "map"
                self.device.taps.clear()
                self.reader.panel = lambda frame: frame

                def native_search(requested, *, frame):
                    self.assertEqual(frame, "map")
                    bot.tap(s.SEARCH, verified_frame=frame)
                    if origin is None:
                        return None
                    self.device.frame = (40, origin, None, None)
                    bot.shot()
                    return 40

                bot.open_search = native_search
                self.assertEqual(bot.open_home_search(40, expected_home=FIXTURE_HOME), expected)
                self.assertEqual(self.device.taps, [s.SEARCH])
                self.assertEqual(bot.home_coordinates, FIXTURE_HOME if expected else None)
                self.assertFalse(self.journal().get("pending"))

    def test_wrong_map_and_unresolved_selection_send_no_inputs(self):
        self.bot.home_coordinates = None
        for scene, selection in (("other", "neutral"), ("map", "unresolved"), ("map", "land")):
            with self.subTest(scene=scene, selection=selection):
                self.device.frame = scene
                self.bot.shot()
                self.reader.map_selection = lambda frame: (selection, None)
                self.bot.open_search = Mock(side_effect=AssertionError("unverified map cannot start search"))
                expected_home = None if selection == "land" else FIXTURE_HOME
                self.assertIsNone(self.bot.open_home_search(40, expected_home=expected_home))
                self.assertEqual(self.device.taps, [])

    def test_already_verified_home_search_keeps_its_current_result_cursor(self):
        self.device.frame = "search"
        panel = (40, FIXTURE_HOME, 2, 5)
        self.reader.panel = lambda frame: panel
        self.bot.open_search = Mock(side_effect=AssertionError("the correct search must stay open"))
        self.assertEqual(self.bot.open_home_search(40, expected_home=FIXTURE_HOME), 40)
        self.assertEqual(self.reader.panel(self.bot.last_im), panel)
        self.assertEqual(self.device.taps, [])

    def test_selected_land_cannot_open_sweep_or_send_a_march(self):
        self.reader.card = lambda frame: None
        self.reader.map_selection = lambda frame: ("land", (570, 933))
        self.device.frame = "map"
        self.bot.shot()
        self.assertEqual(self.bot.try_send(MOB), "unreadable")
        self.assertEqual(self.device.taps, [])
        self.assertNotIn("pending", self.journal())

    def test_local_start_keeps_a_verified_open_panel_and_separate_home(self):
        s.write_json("plan.json", {**PLAN, "local_search_radius": 15})
        self.bot.reload()
        cases = ((40, FIXTURE_HOME, True), (40, (315, 479), True), (40, (320, 485), True),
                 (40, (326, 490), True), (40, (324, 492), True), (40, (326, 491), False),
                 (40, (331, 480), False), (40, None, False), (45, FIXTURE_HOME, False))
        for level, origin, expected in cases:
            with self.subTest(level=level, origin=origin):
                self.bot.home_coordinates = None
                panel = (level, origin, 2, 4)
                self.device.frame = panel
                self.reader.screen = lambda frame: "search"
                self.reader.panel = lambda frame: frame
                self.bot.shot()
                self.bot.open_search_panel = Mock()
                self.assertEqual(self.bot.open_local_search(40, home=FIXTURE_HOME, owner="owner"),
                                 panel if expected else None)
                self.assertEqual(self.bot.home_coordinates, FIXTURE_HOME if expected else None)
                self.bot.open_search_panel.assert_not_called()
                self.assertEqual(self.device.taps, [])

    def test_local_runner_reanchors_far_native_search_before_starting_sweeps(self):
        s.write_json("plan.json", {**PLAN, "local_search_radius": 40})
        self.bot.reload()
        far = (45, (846, 729), None, None)
        near = (45, FIXTURE_HOME, None, None)
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search" if isinstance(frame, tuple) else "map"
        self.bot.run_continuous = Mock(return_value=0)
        self.bot.report = Mock()

        def verify_home(anchor, *, frame, owner, expected_home, allow_neutral_map=False):
            self.assertEqual((anchor, frame, owner, expected_home), ("home", far, "Owner", FIXTURE_HOME))
            self.assertTrue(allow_neutral_map)
            self.device.frame = "verified home"
            self.bot.shot()
            return True

        def reopen_search(frame):
            self.assertEqual(frame, "verified home")
            self.device.frame = fresh_panel
            return self.bot.shot()

        self.bot.go_anchor = Mock(side_effect=verify_home)
        self.bot.open_search_panel = Mock(side_effect=reopen_search)
        for home_verified, fresh_panel, expected in ((True, near, 0), (True, far, 1), (False, near, 1)):
            with self.subTest(home_verified=home_verified, fresh_panel=fresh_panel):
                self.device.frame = far
                self.bot.shot()
                self.bot.home_coordinates = None
                self.bot.go_anchor.reset_mock()
                self.bot.open_search_panel.reset_mock()
                self.bot.run_continuous.reset_mock()
                self.bot.go_anchor.side_effect = verify_home if home_verified else lambda *a, **kw: False

                self.assertEqual(self.bot.run_local("Owner", FIXTURE_HOME), expected)
                self.bot.go_anchor.assert_called_once()
                self.assertEqual(self.bot.open_search_panel.call_count, int(home_verified))
                self.assertEqual(self.bot.run_continuous.call_count, int(expected == 0))
                self.assertEqual(self.bot.home_coordinates, FIXTURE_HOME if expected == 0 else None)
                self.assertIsNone(self.bot.journal["pending"])

    def test_verified_search_navigation_makes_progress_past_first_watchdog_interval(self):
        self.device.frame = "map"
        start = self.bot.shot()
        self.bot.run_context = {"mode": "continuous"}
        self.reader.find_text = lambda frame, pattern, region: (
            (1, 1) if frame == "resources" and "Wood" in pattern or frame == "mobs" and pattern == "^Mobs$" else None)
        self.reader.mobs_chooser_visible = lambda frame: frame == "mobs"
        self.reader.mobs_caption_visible = lambda frame: frame == "panel"
        self.reader.mob_search_panel_ready = lambda frame: frame == "panel"
        transitions = iter(("resources", "mobs", "panel"))

        def delayed_postcondition(predicate, limit):
            self.now += 4
            self.device.frame = next(transitions)
            frame = self.bot.shot()
            return frame if predicate(frame) else None

        self.bot.wait_for = delayed_postcondition
        self.bot.wait_for_screen = lambda label: delayed_postcondition(self.reader.mob_search_panel_ready, 3)
        with self.bot.watch_screen("native Mobs panel entry", 16):
            self.assertEqual(self.bot.open_search_panel(start), "panel")
        self.assertEqual(self.device.taps, [s.SEARCH, s.MOB_TAB, s.MOBS])

    def test_local_start_opens_search_only_from_verified_map_states(self):
        s.write_json("plan.json", {**PLAN, "local_search_radius": 15})
        self.bot.reload()
        land = (320, 485)
        panel = (40, land, None, None)
        cases = (("neutral", None, True, False, panel, True), ("land", land, False, False, panel, True),
                 ("settlement", FIXTURE_HOME, False, False, panel, True), ("neutral", None, False, False, panel, False),
                 ("land", (322, 485), False, True, panel, False), ("unresolved", None, False, True, panel, False),
                 ("neutral", None, False, True, panel, True),
                 ("neutral", None, False, True, (40, (331, 480), None, None), False),
                 ("neutral", None, True, False, (35, land, None, None), True))
        for kind, coordinates, owned, menu, returned, allowed in cases:
            with self.subTest(kind=kind, coordinates=coordinates, owned=owned, returned=returned):
                self.bot.home_coordinates = None
                self.device.taps.clear()
                self.device.frame = "map"
                self.reader.screen = lambda frame: "map"
                self.reader.panel = lambda frame: frame
                self.reader.map_selection = lambda frame: (kind, coordinates)
                self.reader.centered_settlement_owner = Mock(return_value=owned)
                self.reader.world_map_menu_visible = Mock(return_value=menu)
                self.bot.shot()

                def open_native(frame):
                    self.bot.tap(s.SEARCH, verified_frame=frame)
                    self.device.frame = returned
                    return self.bot.shot()

                self.bot.open_search_panel = Mock(side_effect=open_native)
                self.assertEqual(self.bot.open_local_search(40, home=FIXTURE_HOME, owner="owner", known_land=(land,)),
                                 returned if allowed else None)
                verified_map = owned or coordinates == FIXTURE_HOME or coordinates == land or (kind == "neutral" and menu)
                self.assertEqual(self.device.taps, [s.SEARCH] if verified_map else [])
                self.assertEqual(self.bot.home_coordinates, FIXTURE_HOME if allowed else None)
                self.assertIsNone(self.journal().get("pending"))

    def test_widened_search_queries_the_new_bound_instead_of_reusing_a_smaller_empty_scope(self):
        origin = (343, 489)
        s.write_json("plan.json", {**PLAN, "local_search_radius": 40})
        self.bot.reload()
        self.bot.local_home = FIXTURE_HOME
        self.bot.low = 40
        self.bot.empty_search_scopes[(origin, 40)] = self.now
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame
        self.device.frame = (40, origin, None, 0)
        self.bot.shot()

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.frame = (50, origin, None, None)

        def search(panel):
            self.assertEqual(panel, (50, origin, None, None))
            return 50, origin, 1, 2

        self.device.tap = tap
        self.bot.search_once = Mock(side_effect=search)
        self.assertEqual(self.bot.probe("current", 50), (50, 2))
        self.assertEqual(self.device.taps, [s.PLUS])
        self.assertEqual(self.bot.search_result, (50, origin, 1, 2))

        self.device.frame = (40, origin, None, 0)
        self.bot.shot()
        self.bot.set_search_level = Mock(side_effect=lambda *_: self.bot.record_frame((50, (344, 489), None, None),
                                                                                      self.now, 0, 0)[0])
        self.bot.search_once.reset_mock()
        self.assertIsNone(self.bot.probe("current", 50))
        self.bot.search_once.assert_not_called()

    def test_defender_above_the_plan_limit_does_not_open_each_commander_preview(self):
        s.write_json("plan.json", {**PLAN, "safety": {"max_defender_power": 59_381,
                                                     "allowed_difficulties": ["Evenly matched"]}})
        self.bot.reload()
        self.device.frame = "map"
        self.reader.target_power = Mock(return_value=89_800)
        self.bot.select_order = Mock(side_effect=AssertionError("unsafe target must not open an army row"))
        self.bot.leave_army_search = Mock()

        self.assertEqual(self.bot.try_send(MOB), "defender over limit")
        self.assertEqual(self.device.taps, [s.SWEEP])
        self.bot.leave_army_search.assert_called_once_with("armies")
        self.bot.select_order.assert_not_called()
        self.assertIsNone(self.journal().get("pending"))

    def test_defender_revealed_after_one_selection_rejects_the_target_for_all_armies(self):
        s.write_json("plan.json", {**PLAN, "safety": {"max_defender_power": 59_381,
                                                     "allowed_difficulties": ["Evenly matched"]}})
        self.bot.reload()
        self.device.frame = "map"
        self.reader.target_power = Mock(side_effect=[None, 89_800])
        self.bot.select_order = Mock(return_value="armies")
        self.bot.leave_army_search = Mock()

        self.assertEqual(self.bot.try_send(MOB), "defender over limit")
        self.assertEqual(self.device.taps, [s.SWEEP])
        self.bot.select_order.assert_called_once()
        self.bot.leave_army_search.assert_called_once_with("armies")
        self.assertIsNone(self.journal().get("pending"))

    def test_distinct_verified_armies_extend_the_scan_and_repeats_cannot_reset_its_budget(self):
        with self.bot.watch_screen("army selection", 18):
            self.now += 16
            self.bot.mark_verified_army_progress("isildur")
            self.now += 4
            self.bot.check_dwell()
            self.bot.mark_verified_army_progress("balin")
            self.now += 5
            self.bot.check_dwell()
            self.bot.mark_verified_army_progress("balin")
            self.now += 1
            with self.assertRaises(s.ScreenStalled):
                self.bot.check_dwell()

    def test_search_continues_in_a_new_verified_scope_and_cannot_loop_back_to_the_old_one(self):
        self.assert_search_scope_continuation(None, 45, 45)

    def test_nearby_search_cursor_drift_continues_without_an_idle_cycle(self):
        self.bot.local_home = (566, 930)
        self.bot.plan["local_search_radius"] = 40
        self.bot.low = 40
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame
        first = (45, (572, 921), 1, 1)
        nearby = (45, (571, 921), 1, 2)
        recentered = (45, (570, 919), 1, 2)
        target = (45, (573, 924), "Fellbeast")
        observations = []
        probe = self.bot.probe
        self.device.frame = first
        self.bot.shot()

        def query(anchor, upper):
            observations.append((anchor, upper))
            return probe(anchor, upper)

        def probe_nearby(upper, *, exhausted_origin):
            self.assertEqual((upper, exhausted_origin), (50, first[1]))
            self.bot.search_result = nearby
            return 45, 2

        def candidates(anchor, scope, visited):
            if scope == nearby:
                self.bot.search_remaining = 1
                self.device.frame = recentered
                self.bot.shot()
                self.bot.record_search_cursor_drift(scope, recentered)
                return self.bot.search_cursor_issue
            if scope == recentered:
                self.bot.search_remaining = 1
                yield target
            else:
                self.bot.search_remaining = 0

        self.bot.probe = query
        self.bot.probe_nearby_after_empty = Mock(side_effect=probe_nearby)
        self.bot.search_candidates = candidates
        self.bot.can_inspect_sweeps = Mock(return_value=True)
        self.assertEqual(list(self.bot.find(50)), [target])
        self.assertEqual(observations, [("current", 50), ("current", 50)])
        self.bot.probe_nearby_after_empty.assert_called_once()
        self.assertEqual(self.device.taps, [])

    def test_over_limit_defender_prioritizes_a_lower_query_in_a_new_verified_scope(self):
        self.assert_search_scope_continuation(45, 44, 40)

    def assert_search_scope_continuation(self, rejected_level, next_upper, next_level):
        s.write_json("plan.json", {**PLAN, "local_search_radius": 40})
        self.bot.reload()
        self.bot.local_home = FIXTURE_HOME
        self.bot.low = 40
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame
        first = (45, FIXTURE_HOME, 1, 9)
        recentered = (45, (306, 471), 1, 4)
        next_scope = (next_level, recentered[1], 1, 4)
        visited_scopes, seen_targets = [], []

        def query(anchor, upper):
            visited_scopes.append((anchor, upper))
            self.bot.search_result = first if len(visited_scopes) == 1 else next_scope
            return self.bot.search_result[0], self.bot.search_result[3]

        def candidates(anchor, scope, visited):
            seen_targets.append(visited)
            target = MOB if scope == first else (40, (121, 340), "Marshal")
            self.assertNotIn(target[1], visited)
            visited.add(target[1])
            yield target
            if scope == first:
                self.bot.search_power_rejected_level = rejected_level
            self.device.frame = recentered if scope == first else first
            self.bot.shot()
            self.bot.search_cursor_issue = "native scope changed"
            return "native scope changed; prior results unexamined"

        self.bot.probe = query
        self.bot.search_candidates = candidates
        self.assertEqual(list(self.bot.find(45)), [MOB, (40, (121, 340), "Marshal")])
        self.assertEqual(visited_scopes, [("current", 45), ("current", next_upper)])
        self.assertIs(seen_targets[0], seen_targets[1])
        self.assertIn("prior results unexamined", self.bot.search_issue)
        self.assertEqual(self.device.taps, [])

    def test_disabled_difficulty_filter_overrides_label_ceiling_and_ratio_for_exact_order(self):
        safety = {"difficulty_filter_enabled": False, "max_defender_power": 60_000,
                  "min_power_percent_of_defender": 105}
        s.write_json("plan.json", {**PLAN, "safety": safety})
        self.bot.reload()
        self.reader.row = {**ROW, "troop_count": 1000}
        self.reader.difficulty_evidence = lambda frame: (None, True)
        self.reader.encounter_difficulty = lambda frame: None
        self.reader.target_power = lambda frame: 89_800
        self.reader.target = (40, [121, 340])
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), MOB, "Isildur", 279), "error")
        self.reader.target = (40, [120, 340])
        self.reader.order_data = (True, 279, 160)
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), MOB, "Isildur", 279), "error")
        self.reader.order_data = (True, 279, 20)
        self.assertEqual(self.device.taps, [])
        frame = self.bot.shot()
        self.assertIs(self.bot.select_order(frame, "Isildur", MOB), frame)
        self.device.frame = "map"
        self.bot.shot()
        self.assertEqual(self.bot.try_send(MOB), "pending")
        self.assertEqual(self.device.taps, [s.SWEEP, s.SEND])
        order = self.journal()["pending"]
        self.assertIsNone(order["difficulty"])
        self.assertEqual(order["difficulty_status"], "disputed")
        self.assertFalse(order["difficulty_filter_enabled"])
        self.assertEqual(order["defender_power"], 89_800)
        self.assertFalse(validate_plan({**PLAN, "safety": {"difficulty_filter_enabled": False}})
                         ["safety"]["difficulty_filter_enabled"])

    def test_local_start_refuses_map_navigation_while_order_footer_is_visible(self):
        self.device.frame = "map"
        self.reader.army_order_footer_visible = Mock(return_value=True)
        self.bot.open_search_panel = Mock()

        self.assertIsNone(self.bot.open_local_search(40, home=FIXTURE_HOME, owner="owner"))
        self.bot.open_search_panel.assert_not_called()
        self.assertEqual(self.device.taps, [])

    def test_local_start_recovers_from_a_town_army_through_the_navigation_graph(self):
        from navigation import NavigationView

        back = (0.04, 0.04)
        native = (40, FIXTURE_HOME, 1, 4)
        views = {"army": NavigationView("army", "back", back),
                 "city": NavigationView("settlement", "back", back),
                 "map": NavigationView("map")}
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)
        self.reader.world_map_menu_visible = lambda frame: frame == "map"
        self.reader.panel = lambda frame: frame
        self.device.shot = Mock(side_effect=["army", "city", "map", native])
        self.bot.open_search_panel = Mock(side_effect=lambda frame: self.bot.shot())

        self.assertEqual(self.bot.open_local_search(40, home=FIXTURE_HOME, owner="owner"), native)
        self.assertEqual(self.device.taps, [back, back])
        self.bot.open_search_panel.assert_called_once_with("map")
        self.assertIsNone(self.bot.journal["pending"])

    def test_local_start_leaves_only_a_matching_battle_report_before_searching(self):
        report = self.reader.battle_detail("reports")
        native = (40, FIXTURE_HOME, 1, 4)
        self.reader.screen = lambda frame: "search" if frame == native else frame
        self.reader.panel = lambda frame: frame
        self.bot.journal["receipts"] = [{**report, "binding": self.bot.binding}]

        for matches in (False, True):
            with self.subTest(matches=matches):
                self.device.taps.clear()
                self.reader.battle_detail = lambda frame: report if matches else {**report, "coordinates": [121, 340]}
                self.device.shot = Mock(side_effect=["reports", native])
                self.bot.shot()

                self.assertEqual(self.bot.open_local_search(40, home=FIXTURE_HOME, owner="owner"),
                                 native if matches else None)
                self.assertEqual(self.device.taps, [s.BACK] if matches else [])
                self.assertEqual(self.device.shot.call_count, 2 if matches else 1)
                self.assertIsNone(self.bot.journal["pending"])

    def test_local_search_radius_is_optional_and_requires_whole_map_units(self):
        self.assertNotIn("local_search_radius", validate_plan(PLAN))
        for radius in (0, 15):
            self.assertEqual(validate_plan({**PLAN, "local_search_radius": radius})["local_search_radius"], radius)
        for radius in (-1, True, 15.5, "15", None):
            with self.subTest(radius=radius), self.assertRaisesRegex(ValueError, "local_search_radius"):
                validate_plan({**PLAN, "local_search_radius": radius})

    def test_open_search_reuses_the_verified_frame_that_reaches_requested_level(self):
        self.reader.find_text = lambda frame, pattern, box: (210, 80)
        self.reader.panel = lambda frame: (
            39 if frame == "initial search" else 40, FIXTURE_HOME, None, None
        )
        self.reader.mob_search_panel_ready = lambda frame: frame in ("initial search", "adjusted search")
        self.device.shot = Mock(side_effect=("mob menu", "initial search", "adjusted search"))
        self.assertEqual(self.bot.open_search(40), 40)
        self.assertEqual(self.device.shot.call_count, 3)
        self.assertEqual(self.device.taps, [s.SEARCH, s.MOBS, s.PLUS])

    def test_search_ceiling_accepts_fresh_unchanged_native_level_at_same_origin(self):
        start = (45, FIXTURE_HOME, None, None)
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.device.frame = start
        frame = self.bot.shot()

        def unchanged(predicate, limit):
            self.assertFalse(predicate(self.bot.shot()))
            return None

        self.bot.wait_for = unchanged
        self.assertEqual(self.bot.set_search_level(frame, 50), 45)
        self.device.frame = (45, (316, 480), None, None)
        self.assertIsNone(self.bot.set_search_level(frame, 50))
        self.assertEqual(self.device.taps, [s.PLUS, s.PLUS])

    def test_visible_search_slider_ceiling_avoids_pressing_plus_above_game_maximum(self):
        self.device.frame = (45, FIXTURE_HOME, None, None)
        self.reader.panel = lambda frame: frame
        self.reader.search_slider_at_ceiling = Mock(return_value=True)
        frame = self.bot.shot()
        self.bot.wait_for = Mock(side_effect=AssertionError("verified ceiling already satisfies search"))
        self.assertEqual(self.bot.set_search_level(frame, 50), 45)
        self.assertEqual(self.bot.set_search_level(frame, 50), 45)
        self.assertEqual(self.device.taps, [])

    def test_fast_search_screen_requires_both_exact_caption_and_scope(self):
        reader = object.__new__(s.Reader)
        reader.read_fixed_line = Mock(return_value=None)
        reader.read = Mock(return_value=[("Search for", 390, 240), ("wandering troops", 412, 275)])
        reader.panel = Mock(return_value=(40, FIXTURE_HOME, 2, 5))
        self.assertTrue(reader.mob_search_panel_ready(None))
        reader.panel.return_value = (40, None, 2, 5)
        self.assertFalse(reader.mob_search_panel_ready(None))
        reader.read.return_value = [("Search for resources", 390, 240)]
        reader.panel.return_value = (40, FIXTURE_HOME, 2, 5)
        self.assertFalse(reader.mob_search_panel_ready(None))
        self.assertEqual(reader.panel.call_count, 2)

    def test_search_reuses_the_current_chooser_after_a_workflow_yield(self):
        self.device.frame = "chooser"
        self.reader.mobs_chooser_visible = lambda frame: frame == "chooser"
        self.reader.mobs_caption_visible = Mock(return_value=False)
        dismiss_to_panel = self.device.tap

        def tap(*point):
            dismiss_to_panel(*point)
            self.assertEqual(point, s.MOBS)
            self.device.frame = "search"

        self.device.tap = tap
        before = self.bot.shot()
        self.assertEqual(self.bot.open_search_panel(before), "search")
        self.assertEqual(self.device.taps, [s.MOBS])
        self.assertEqual(self.bot.capture_count, 2)

    def test_search_waits_for_exact_scope_on_an_already_visible_mobs_panel(self):
        self.device.frame = "search"
        self.reader.mobs_chooser_visible = Mock(return_value=True)
        self.reader.mobs_caption_visible = Mock(return_value=True)
        self.reader.mob_search_panel_ready = Mock(side_effect=(False, True))
        before = self.bot.shot()
        self.assertEqual(self.bot.open_search_panel(before), "search")
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.bot.capture_count, 2)

    @unittest.skipUnless(os.getenv("RTW_SEARCH_CHOOSER_FIXTURES"), "saved native Search chooser states were not supplied")
    def test_saved_search_open_preserves_the_already_restored_native_scope(self):
        evidence = Path(os.environ["RTW_SEARCH_CHOOSER_FIXTURES"])
        frames = [s.recognition_frame(s.cv2.imread(str(evidence / f"finding-1-frame-{index}.jpg")), 1920)
                  for index in range(3)]
        restored, reopened, closed = frames
        self.bot.r = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.assertTrue(self.bot.r.mobs_chooser_visible(restored))
        self.assertTrue(self.bot.r.mob_search_panel_ready(restored))
        self.assertTrue(self.bot.r.mob_search_panel_ready(reopened))
        self.assertFalse(self.bot.r.mobs_chooser_visible(closed))
        scope = (45, (566, 930), None, None)
        self.assertEqual(self.bot.r.panel(restored), scope)
        self.assertEqual(self.bot.r.panel(reopened), scope)

        def tap(*point):
            self.device.taps.append(point)
            self.device.frame = restored if point == s.SEARCH else reopened

        self.device.frame = closed
        self.device.tap = tap
        before = self.bot.shot()
        self.assertEqual(self.bot.open_search(45, frame=before, expected_origin=scope[1]), 45)
        self.assertEqual(self.bot.r.panel(self.bot.last_im), scope)
        self.assertEqual(self.device.taps, [s.SEARCH])
        self.assertEqual(self.bot.capture_count, 2)

    def test_fixed_mobs_caption_reuses_the_authoritative_scope_read(self):
        reader = object.__new__(s.Reader)
        reader.read_fixed_line = Mock(side_effect=("Search for", "wandering troops", "Search for", "wandering troops"))
        reader.read = Mock(side_effect=AssertionError("exact caption does not need detection"))
        reader.panel = Mock(side_effect=((40, FIXTURE_HOME, 2, 5), (40, None, 2, 5)))
        self.assertTrue(reader.mob_search_panel_ready(None))
        self.assertFalse(reader.mob_search_panel_ready(None))

    def test_verified_search_panel_advances_without_reopening_or_recapturing_it(self):
        current = (40, FIXTURE_HOME, 2, 5)
        following = (40, FIXTURE_HOME, 3, 5)
        self.device.frame = current
        self.bot.shot()
        self.reader.panel = lambda frame: frame
        self.reader.mob_search_panel_ready = lambda frame: frame == current
        self.reader.screen = Mock(side_effect=AssertionError("unexpected generic scene read"))
        self.bot.open_search = Mock(side_effect=AssertionError("unexpected reopen"))
        tap = self.device.tap

        def advance(*at):
            tap(*at)
            if at == s.GO:
                self.device.frame = following

        self.device.tap = advance
        self.assertEqual(self.bot.restore_search_index(following), following)
        self.assertEqual(self.device.taps, [s.GO])
        self.assertEqual(self.bot.capture_count, 2)

    def test_return_animation_recovers_native_cursor_without_home_navigation(self):
        current = (40, FIXTURE_HOME, 2, 5)
        following = (40, FIXTURE_HOME, 3, 5)
        self.reader.screen = lambda frame: "other"
        self.reader.mob_search_panel_ready = lambda frame: frame == current
        self.reader.panel = lambda frame: frame
        self.device.shot = Mock(side_effect=["returning to map", current, following])
        self.bot.open_search = Mock(side_effect=AssertionError("unexpected reopen"))
        self.bot.shot()
        self.assertEqual(self.bot.restore_search_index(following), following)
        self.assertEqual(self.device.taps, [s.GO])
        self.assertEqual(self.device.shot.call_count, 3)

    def test_native_cursor_waits_through_lingering_order_footer_before_any_tap(self):
        current = (40, FIXTURE_HOME, 2, 5)
        following = (*current[:2], 3, 5)
        self.reader.screen = lambda frame: "map" if frame == "order footer fading" else "other"
        self.reader.army_order_footer_visible = lambda frame: frame == "order footer fading"
        self.reader.mob_search_panel_ready = lambda frame: frame in (current, following)
        self.reader.panel = lambda frame: frame
        self.device.shot = Mock(side_effect=["transition", "order footer fading", current, following])
        self.bot.open_search = Mock(side_effect=AssertionError("map toolbar still has the fading order footer"))
        self.bot.shot()

        self.assertEqual(self.bot.restore_search_index(following), following)
        self.assertEqual(self.device.taps, [s.GO])
        self.assertEqual(self.device.shot.call_count, 4)

    def test_unverified_next_result_does_not_restart_search_from_home(self):
        scope = (40, FIXTURE_HOME, 1, 5)

        def probe(anchor, upper):
            self.assertEqual(anchor, "current")
            self.bot.search_result = scope
            return upper, scope[3]

        self.bot.probe = probe
        self.bot.open_search_candidate = Mock(return_value=MOB)
        self.bot.restore_search_index = Mock(return_value=None)
        self.reader.screen = lambda frame: "map"
        self.assertEqual(list(self.bot.find(40)), [MOB])
        self.bot.open_search_candidate.assert_called_once_with(scope)
        self.bot.restore_search_index.assert_called_once_with((40, FIXTURE_HOME, 2, 5))
        self.assertEqual(self.bot.search_issue, "next native search result could not be verified")
        self.assertTrue(self.bot.search_observed_results)
        self.assertEqual(self.bot.search_remaining, 4)

    def test_empty_local_search_checks_one_distinct_nearby_origin_without_lowering_the_level(self):
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.device.swipe = Mock()
        for nearby, should_search in (((318, 486), True), ((330, 486), False), (FIXTURE_HOME, False)):
            with self.subTest(nearby=nearby):
                self.bot.next_local_empty_recovery = 0
                self.bot.local_search_pans.clear()
                self.device.swipe.reset_mock()
                self.device.frame = "search"
                self.bot.shot()
                self.reader.panel = lambda frame: (40, FIXTURE_HOME if frame == "search" else nearby, None, None)
                self.bot.search_scene = lambda frame: "search"

                def leave(_frame):
                    self.device.frame = "map"
                    return self.bot.shot()

                def reopened(upper, *, frame):
                    self.assertEqual((upper, frame), (40, "map"))
                    self.device.frame = "nearby"
                    self.bot.shot()
                    return 40

                self.bot.leave_known_screen = leave
                self.bot.wait_for_search_surface = lambda: self.bot.shot()
                self.bot.open_search = reopened
                self.bot.probe = Mock(return_value=(40, 3))

                self.assertEqual(self.bot.probe_nearby_after_empty(40), (40, 3) if should_search else None)
                self.assertIsNone(self.bot.probe_nearby_after_empty(40))
                self.device.swipe.assert_called_once()
                if should_search:
                    self.bot.probe.assert_called_once_with("current", 40)
                else:
                    self.bot.probe.assert_not_called()

    def test_empty_scope_tries_a_different_pan_without_waiting_for_the_same_scope_expiry(self):
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.reader.panel = lambda frame: (45, FIXTURE_HOME, 0, 0)
        self.bot.search_scene = lambda frame: "search" if frame == "search" else "map"
        self.device.swipe = Mock()

        def capture(frame):
            self.device.frame = frame
            return self.bot.shot()

        self.bot.leave_known_screen = lambda _: capture("map")
        self.bot.wait_for_search_surface = lambda: capture("map")

        def reopen(upper, *, frame):
            self.assertEqual((upper, frame), (50, "map"))
            capture("search")
            return 45

        self.bot.open_search = reopen
        self.bot.probe = Mock(side_effect=AssertionError("same empty coordinates cannot be searched again"))
        capture("search")
        self.assertIsNone(self.bot.probe_nearby_after_empty(50))
        self.now += 10
        self.assertIsNone(self.bot.probe_nearby_after_empty(50))
        self.assertEqual(self.device.swipe.call_args_list,
                         [call(*s.LOCAL_SEARCH_PANS[0], 300), call(*s.LOCAL_SEARCH_PANS[1], 300)])

    def test_empty_search_can_drag_the_verified_compact_land_selection(self):
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        nearby = (FIXTURE_HOME[0] + 2, FIXTURE_HOME[1])
        self.device.swipe = Mock()

        def capture(frame):
            self.device.frame = frame
            return self.bot.shot()

        capture("search")
        self.reader.panel = lambda frame: (45, nearby if frame == "new search" else FIXTURE_HOME, 0, 0)
        self.reader.centered_land_details = lambda frame: (None, None) if frame.startswith("compact") else None
        self.reader.compact_land_selection = lambda frame: frame.startswith("compact")
        self.reader.world_map_menu_visible = lambda frame: frame.startswith("compact")
        self.bot.search_scene = lambda frame: "search" if frame.endswith("search") else "map"
        self.bot.leave_known_screen = lambda _: capture("compact first")

        def observe(predicate, *, limit):
            settled = capture("compact settled")
            return settled if predicate(settled) else None

        def open_nearby(level, *, frame):
            self.assertEqual((level, frame), (50, "map"))
            capture("new search")
            return 45

        self.bot.wait_for = observe
        self.bot.wait_for_search_surface = lambda: capture("map")
        self.bot.open_search = open_nearby
        self.bot.probe = Mock(return_value=(45, 2))
        self.assertEqual(self.bot.probe_nearby_after_empty(50), (45, 2))
        self.device.swipe.assert_called_once_with(*s.LOCAL_SEARCH_PANS[0], 300)
        self.bot.probe.assert_called_once_with("current", 50)
        self.assertEqual(self.device.taps, [])

    def test_empty_search_recovery_closes_the_exact_land_card_before_dragging(self):
        self.bot.local_home = FIXTURE_HOME
        self.bot.plan["local_search_radius"] = 15
        self.device.frame = "search"
        self.bot.shot()
        self.reader.panel = lambda frame: (40, FIXTURE_HOME, None, None)
        self.reader.world_map_menu_visible = lambda frame: True
        self.bot.search_scene = lambda frame: "search" if frame == "search" else "map"
        land_states = {"opening land card": (None, (834, 392)), "land card": ((316, 480), (834, 392))}
        self.reader.centered_land_details = land_states.get
        self.reader.map_selection = lambda frame: ("land" if frame == "card unreadable" else "neutral", None)
        self.device.swipe = Mock(side_effect=lambda *args: self.assertEqual(self.device.taps, [s.pt(834, 392)]))

        def capture(frame):
            self.device.frame = frame
            return self.bot.shot()

        frames = iter(("opening land card", "card unreadable", "land card", "map"))

        def wait(predicate, limit):
            for name in frames:
                frame = capture(name)
                if predicate(frame):
                    return frame
            return None

        self.bot.leave_known_screen = lambda frame: capture("opening land card")
        self.bot.wait_for = wait
        self.bot.wait_for_search_surface = lambda: capture("map")
        self.bot.open_search = Mock(return_value=None)

        self.assertIsNone(self.bot.probe_nearby_after_empty(40))
        self.assertEqual(self.device.taps, [s.pt(834, 392)])
        self.device.swipe.assert_called_once()
        self.bot.open_search.assert_called_once_with(40, frame="map")

    def test_local_session_resume_uses_verified_nearby_selection_without_reentering_castle(self):
        s.write_json("plan.json", {**PLAN, "session_id": "resuming", "local_search_radius": 15})
        older = {"binding": self.bot.binding, "session_id": "older", "home": list(FIXTURE_HOME)}
        own_result = {**older, "session_id": "resuming", "reported_at": TIME - 1}
        self.bot.journal.update(marches=[older], receipts=[own_result])
        self.device.frame = "map"
        self.reader.centered_settlement_owner = lambda _frame, owner: owner == "Home"
        nearby = (316, 480)
        self.reader.map_selection = Mock(return_value=("land", nearby))
        self.bot.open_local_search = Mock(return_value=(45, nearby, None, None))
        self.bot.go_anchor = Mock(return_value=False)
        self.bot.run_continuous = Mock(return_value=0)

        self.assertEqual(self.bot.run_local("Home", FIXTURE_HOME), 0)
        self.bot.open_local_search.assert_called_once_with(45, home=FIXTURE_HOME, owner="Home", known_land=(nearby,))
        self.bot.go_anchor.assert_not_called()
        self.assertEqual(self.device.taps, [])

        self.bot.open_local_search.reset_mock()
        self.bot.report = Mock()
        self.assertEqual(self.bot.run_local("Wrong name", FIXTURE_HOME), 1)
        self.bot.open_local_search.assert_not_called()
        self.bot.go_anchor.assert_called_once_with("home", owner="Wrong name", expected_home=FIXTURE_HOME, frame="map")

    def test_automatic_roster_uses_current_exact_troops_and_defender_power_without_old_battles(self):
        plan = {"session_id": "full-roster", "selection": {"mode": "auto", "max_total_commanders": None,
                                                         "max_concurrent": None, "exclude": ["Boromir"],
                                                         "auto": {"min_troops": 1}},
                "safety": {"allowed_difficulties": ["Evenly matched"], "max_defender_power": 51810,
                           "min_power_percent_of_defender": 115}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.assertFalse(self.bot.plan_error)
        self.assertIsNone(self.bot.concurrency())
        row = {**ROW, "name": "Faramir", "troop_count": 2500, "power": 60000}
        self.assertEqual(self.bot.check_row(row, MOB)[1], "")
        self.assertEqual(self.bot.matchup(row, MOB, 51810, 10, 180, "evenly matched"), ("", None))
        self.assertTrue(self.bot.check_row({**row, "troop_count": None}, MOB)[1])
        self.assertTrue(self.bot.check_row({**row, "name": "Boromir"}, MOB)[1])
        self.assertTrue(self.bot.matchup({**row, "power": 50000}, MOB, 51810, 10, 180, "evenly matched")[0])
        self.assertTrue(self.bot.matchup(row, MOB, 51810, 10, 180, None)[0])

    def test_cycle_reports_unverified_preview_and_cursor_instead_of_empty_search(self):
        self.bot.once = True
        self.bot.try_send = Mock(return_value="unreadable")

        def candidates(rules):
            yield MOB
            self.bot.search_issue = "next native search result could not be verified"
            self.bot.search_remaining = 4

        self.bot.candidates = candidates
        self.bot.cycle()
        self.assertEqual(self.bot.state, "target or army preview could not be verified. "
                         "next native search result could not be verified. 4 search results unexamined")
        self.assertEqual(self.device.taps, [])

    def test_army_timeout_recovers_native_search_and_tries_the_next_target(self):
        first, second = MOB, (40, (121, 340), "Marshal")
        self.bot.candidates = lambda rules: iter((first, second))
        self.device.frame = "armies"
        self.bot.shot()
        self.bot.is_army_screen = lambda frame: frame == "armies"
        self.bot.leave_army_search = Mock(return_value="map")
        self.bot.try_send = Mock(side_effect=[s.ScreenStalled("army selection timed out"), "pending"])

        self.bot.cycle()

        self.bot.leave_army_search.assert_called_once_with("armies")
        self.assertEqual([call.args[0] for call in self.bot.try_send.call_args_list], [first, second])
        self.assertEqual(self.bot.state, "awaiting a matching battle report")

    def test_over_limit_quote_skips_difficulty_ocr_at_exact_selected_target(self):
        self.device.frame = "map"
        self.reader.order = Mock(return_value=(True, 871, 20))
        self.reader.encounter_difficulty = Mock(side_effect=AssertionError("unnecessary difficulty read"))
        self.bot.is_army_screen = lambda frame: frame == "armies"
        self.bot.leave_army_search = Mock()
        self.bot.commit_dispatch = Mock(side_effect=AssertionError("over-limit order attempted"))

        self.assertEqual(self.bot.try_send(MOB), "far")
        self.reader.encounter_difficulty.assert_not_called()
        self.bot.commit_dispatch.assert_not_called()
        self.assertNotIn(s.SEND, self.device.taps)

    def test_one_armys_travel_refusal_does_not_reserve_the_target_against_a_later_army(self):
        self.device.frame = "map"
        self.bot.candidates = lambda _: (mob for mob in (MOB,) if not self.bot.search_target_blocked(mob[1]))
        self.bot.wait_after_search = Mock()
        for refusal in ("far", "range"):
            with self.subTest(refusal=refusal):
                self.bot.used.clear()
                self.bot.try_send = Mock(side_effect=[refusal, "pending"])
                self.bot.cycle()
                self.assertEqual(self.bot.try_send.call_count, 1)
                self.assertFalse(self.bot.search_target_blocked(MOB[1]))
                self.bot.cycle()
                self.assertEqual(self.bot.try_send.call_args_list, [call(MOB), call(MOB)])
                self.assertEqual(self.bot.state, "awaiting a matching battle report")

        self.bot.journal["pending"] = {"coordinates": list(MOB[1])}
        self.assertTrue(self.bot.search_target_blocked(MOB[1]))

    def test_army_selection_accepts_a_fresh_highlight_after_one_stale_capture(self):
        self.bot.is_army_screen = lambda frame: frame in ("before tap", "stale", "selected")
        self.reader.armies = lambda _frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
        self.reader.sweep_target = lambda frame: self.reader.target
        self.bot.highlighted = lambda frame, y: y == (130 if frame == "selected" else 315)
        captures = []

        def wait(predicate, limit):
            self.assertEqual(limit, 1.5)
            for frame in ("stale", "selected"):
                self.device.frame = frame
                captured = self.bot.shot()
                captures.append(captured)
                if predicate(captured):
                    return captured
            return None

        self.bot.wait_for = wait
        self.device.frame = "before tap"
        self.assertEqual(self.bot.select_order(self.bot.shot(), ROW["name"], MOB), "selected")
        self.assertEqual(captures, ["stale", "selected"])
        self.assertEqual(self.device.taps, [s.pt(243, 172)])

    def test_slow_first_capture_allows_one_fresh_same_target_quote(self):
        for next_quote, result, captures in (
            ("ready", "ready", 3),
            ("different target", None, 3),
            ("different level", None, 3),
            ("wrong highlight", None, 3),
            ("still faded", None, 3),
        ):
            with self.subTest(next_quote=next_quote):
                bot = self.make_bot()
                self.device.taps.clear()
                self.reader.armies = lambda frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
                self.reader.sweep_target = lambda frame: {
                    "different target": (40, [121, 340]), "different level": (39, [120, 340])
                }.get(frame, self.reader.target)
                self.reader.encounter_difficulty = lambda frame: "evenly matched" if frame == "ready" else None
                self.reader.order = lambda frame: (True, None if frame == "forming" else 279, 20)
                bot.is_army_screen = lambda frame: True
                bot.highlighted = lambda frame, y: y == (315 if frame in ("before", "wrong highlight") else 130)
                frames = iter(("before", "forming", next_quote))

                def capture():
                    self.now += 1.62
                    return next(frames)

                self.device.shot = capture
                self.assertEqual(bot.select_order(bot.shot(), ROW["name"], MOB), result)
                self.assertEqual(bot.capture_count, captures)
                self.assertEqual(self.device.taps, [s.pt(243, 172)])
                if result:
                    self.assertEqual(bot.commit_dispatch(bot.last_im, MOB, ROW["name"], 279), "pending")
                    self.assertEqual(self.device.taps.count(s.SEND), 1)
                    self.assertEqual(self.journal()["pending"]["coordinates"], [120, 340])
                    s.write_json("dispatch.json", {"pending": None, "receipts": [], "sessions": {}, "marches": []})
                else:
                    self.assertFalse(self.journal().get("pending"))

    def test_conflicting_first_post_tap_target_never_earns_another_quote_read(self):
        self.bot.is_army_screen = lambda frame: True
        self.reader.armies = lambda frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
        self.reader.sweep_target = lambda frame: (40, [121, 340])
        self.bot.highlighted = lambda frame, y: y == (315 if frame == "before" else 130)
        self.device.shot = Mock(side_effect=["before", "changed"])
        self.assertIsNone(self.bot.select_order(self.bot.shot(), ROW["name"], MOB))
        self.assertEqual(self.device.shot.call_count, 2)
        self.assertEqual(self.device.taps, [s.pt(243, 172)])
        self.assertNotIn("pending", self.journal())

    def test_faded_banner_on_complete_quote_gets_one_fresh_read_without_sending(self):
        self.bot.is_army_screen = lambda frame: True
        self.reader.armies = lambda frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
        self.reader.sweep_target = lambda frame: self.reader.target
        self.reader.encounter_difficulty = Mock(return_value=None)
        self.bot.highlighted = lambda frame, y: y == (315 if frame == "before" else 130)
        self.device.shot = Mock(side_effect=["before", "faded", "still faded"])
        self.assertIsNone(self.bot.select_order(self.bot.shot(), ROW["name"], MOB))
        self.assertEqual([call.args[0] for call in self.reader.encounter_difficulty.call_args_list],
                         ["faded", "still faded"])
        self.assertEqual(self.device.shot.call_count, 3)
        self.assertEqual(self.device.taps, [s.pt(243, 172)])
        self.assertNotIn("pending", self.journal())

    def test_fast_preview_cannot_replace_the_exact_current_quote_before_send(self):
        self.reader.fast_order_preview = Mock(return_value={
            "target": (40, [120, 340]), "stamina": ROW["stamina"], "seconds": 279,
            "cost": 20, "power": self.reader.target_power("selected"), "difficulty": "evenly matched",
        })
        self.reader.encounter_difficulty = Mock(return_value=None)
        self.bot.highlighted = lambda frame, y: True
        self.device.frame = "armies"
        current = self.bot.shot()
        self.assertIsNone(self.bot.select_order(current, ROW["name"], MOB))
        self.assertEqual(self.bot.commit_dispatch(current, MOB, ROW["name"], 279), "skip")
        self.assertEqual(self.device.taps, [])
        self.assertNotIn("pending", self.journal())

    def test_raw_quote_conflict_stops_selection_without_retry_or_send(self):
        self.bot.is_army_screen = lambda frame: True
        self.reader.armies = lambda frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
        self.reader.sweep_target = lambda frame: self.reader.target
        self.bot.highlighted = lambda frame, y: y == (315 if frame == "before" else 130)
        self.reader.fast_order_preview = Mock(return_value={
            "target": self.reader.target, "stamina": ROW["stamina"], "seconds": 278,
            "cost": 20, "power": 51810, "difficulty": "evenly matched",
        })
        self.bot.observe_event = Mock()
        self.device.shot = Mock(side_effect=["before", "conflicting"])
        self.assertIsNone(self.bot.select_order(self.bot.shot(), ROW["name"], MOB))
        self.bot.observe_event.assert_any_call("order_conflict", fields=["seconds"])
        self.assertEqual(self.device.shot.call_count, 2)
        self.assertEqual(self.device.taps, [s.pt(243, 172)])
        self.assertNotIn("pending", self.journal())

    def test_same_army_and_target_recover_after_ambiguous_first_difficulty_read(self):
        self.bot.is_army_screen = lambda frame: True
        self.reader.armies = lambda frame: [ROW, {**ROW, "name": "Another commander", "y": 315}]
        self.reader.sweep_target = lambda frame: self.reader.target
        self.bot.highlighted = lambda frame, y: y == (315 if frame == "before" else 130)
        self.reader.difficulty_evidence = lambda frame: ("evenly matched" if frame == "stable" else None, False)
        self.device.shot = Mock(side_effect=["before", "forming", "stable"])
        selected = self.bot.select_order(self.bot.shot(), ROW["name"], MOB)
        self.assertEqual(selected, "stable")
        self.assertEqual(self.device.shot.call_count, 3)
        self.assertEqual(self.bot.commit_dispatch(selected, MOB, ROW["name"], 279), "pending")
        self.assertEqual(self.device.taps, [s.pt(243, 172), s.SEND])

    def test_send_refuses_any_conflicting_fast_quote_even_when_the_full_quote_matches(self):
        self.bot.highlighted = lambda frame, y: True
        self.device.frame = "armies"
        current = self.bot.shot()
        expected = {"target": (40, [120, 340]), "stamina": ROW["stamina"], "seconds": 279,
                    "cost": 20, "power": self.reader.target_power(current), "difficulty": "evenly matched"}
        self.reader.fast_order_preview = Mock()
        for change in (
            {"target": (40, [121, 340])},
            {"target": (41, [120, 340])},
            {"stamina": ROW["stamina"] - 1},
            {"cost": 21},
            {"power": expected["power"] + 1, "difficulty": None},
        ):
            with self.subTest(change=change):
                self.reader.fast_order_preview.return_value = {**expected, **change}
                self.assertEqual(self.bot.commit_dispatch(current, MOB, ROW["name"], 279), "error")
                self.assertEqual(self.device.taps, [])
                self.assertNotIn("pending", self.journal())
        self.reader.fast_order_preview.return_value = expected
        self.assertEqual(self.bot.commit_dispatch(current, MOB, ROW["name"], 279), "pending")
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertEqual(self.journal()["pending"]["coordinates"], [120, 340])

    @unittest.skipUnless(os.getenv("RTW_COUNTDOWN_PREVIEW_FIXTURE"), "saved countdown preview was not supplied")
    def test_saved_countdown_preview_can_commit_exactly_once(self):
        image = s.cv2.imread(os.environ["RTW_COUNTDOWN_PREVIEW_FIXTURE"])
        self.assertIsNotNone(image)
        commander = "Dáin Ironfoot"
        mob = (40, (571, 934), "Swan Knight")
        s.write_json("plan.json", {**PLAN, "sweep": [{**PLAN["sweep"][0], "commander": commander}]})
        self.bot.reload()
        self.bot.r = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.bot.highlighted = s.Sweeper.highlighted
        self.device.frame = image
        frame = self.bot.shot()
        self.assertEqual(self.bot.r.order_banner(frame), "evenly matched")
        self.assertEqual(self.bot.r.encounter_difficulty(frame), "evenly matched")
        self.assertEqual(self.bot.r.fast_order_preview(frame),
                         {"target": (40, [571, 934]), "cost": 10, "stamina": 150, "seconds": 194,
                          "power": 51810, "difficulty": "evenly matched"})
        self.assertEqual(self.bot.commit_dispatch(frame, mob, commander, 194), "pending")
        self.assertEqual(self.bot.commit_dispatch(frame, mob, commander, 194), "pending")
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertEqual(self.journal()["pending"]["coordinates"], [571, 934])

    def test_preview_refusal_closes_army_order_so_the_search_cursor_can_resume(self):
        self.device.frame = "map"
        self.bot.select_order = lambda frame, commander, mob, **quote_limits: frame
        self.bot.commit_dispatch = Mock(return_value="error")
        self.bot.leave_army_search = Mock()
        self.assertEqual(self.bot.try_send(MOB), "unreadable")
        self.bot.leave_army_search.assert_called_once_with("armies")
        self.assertEqual(self.device.taps, [s.SWEEP])
        self.assertNotIn("pending", self.journal())

    @unittest.skipUnless(os.getenv("RTW_ARMY_ENTRY_FIXTURES"), "saved Sweep transition was not supplied")
    def test_army_entry_waits_on_unchanged_heading_then_verifies_the_new_screen(self):
        root = Path(os.environ["RTW_ARMY_ENTRY_FIXTURES"])
        before, closing, armies = (s.cv2.imread(str(root / f"frame-{i:02d}.jpg")) for i in (17, 18, 19))
        self.assertTrue(all(frame is not None for frame in (before, closing, armies)))
        self.bot.r = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.assertFalse(self.bot.is_army_screen(closing))
        self.bot.r.invalidate()
        self.device.shot = Mock(side_effect=(closing, armies))
        with patch.object(self.bot, "is_army_screen", wraps=self.bot.is_army_screen) as checked:
            self.assertIs(self.bot.wait_for_screen("armies", after_sweep=before), armies)
        self.assertEqual(self.device.shot.call_count, 2)
        checked.assert_called_once()
        self.assertIs(checked.call_args.args[0], armies)
        self.assertEqual(self.device.taps, [])

    def test_army_entry_checks_unfamiliar_layout_after_the_first_unchanged_frame(self):
        before = np.zeros((360, 640, 3), dtype=np.uint8)
        unchanged = before.copy()
        self.bot.is_army_screen = Mock(return_value=True)
        ready = self.bot.after_heading_changes(before, s.SWEEP_HEADING_BOX, self.bot.is_army_screen)
        self.assertFalse(ready(unchanged))
        self.bot.is_army_screen.assert_not_called()
        self.assertTrue(ready(unchanged))
        changed = before.copy()
        changed[10:40, 380:500] = 255
        self.assertTrue(self.bot.after_heading_changes(before, s.SWEEP_HEADING_BOX, self.bot.is_army_screen)(changed))

    @unittest.skipUnless(os.getenv("RTW_ARMY_ENTRY_FIXTURES"), "saved mob card transition was not supplied")
    def test_search_focus_skips_fading_panel_and_reads_exact_mob_card(self):
        root = Path(os.environ["RTW_ARMY_ENTRY_FIXTURES"])
        panel, closing, card = (s.cv2.imread(str(root / f"frame-{i:02d}.jpg")) for i in (15, 16, 17))
        self.assertTrue(all(frame is not None for frame in (panel, closing, card)))
        self.bot.r = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.device.frame = panel
        self.bot.shot()
        self.device.shot = Mock(side_effect=(closing, card))
        with patch.object(self.bot.r, "card", wraps=self.bot.r.card) as read_card:
            self.assertEqual(self.bot.open_search_candidate((40, (566, 930), 1, 1)), (40, (552, 936), "Swan Knight"))
        read_card.assert_called_once()
        self.assertIs(read_card.call_args.args[0], card)
        self.assertEqual(self.device.shot.call_count, 2)
        self.assertEqual(self.device.taps, [s.MOB])

    def prepare_jpeg_order_capture(self):
        before, jpeg, raw = (np.full((90, 160, 3), value, dtype=np.uint8) for value in (25, 50, 75))
        self.device.frame = before
        self.device.shot = Mock(side_effect=lambda: self.device.frame)
        self.device.capture_id, self.device.raw_supported = (None,), True
        self.device.w, self.device.h, self.device.input_generation = 160, 90, 0
        self.bot.jpeg_first_order = True
        self.bot.is_army_screen = lambda frame: True
        self.bot.highlighted = lambda frame, y: frame is not before and y == ROW["y"]
        self.reader.sweep_target = Mock(return_value=self.reader.target)
        self.reader.order = Mock(return_value=self.reader.order_data)

        def tap(x, y):
            self.device.taps.append((x, y))
            self.device.input_generation += 1
            self.device.frame = raw

        self.device.tap = tap
        request = Mock(return_value=b"test jpeg")
        routes = {"jpeg": (request, Mock(return_value=jpeg))}
        return self.bot.shot(), jpeg, raw, request, routes

    def test_jpeg_order_uses_only_first_complete_frame_and_has_no_raw_recapture(self):
        first, jpeg, _, request, routes = self.prepare_jpeg_order_capture()
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            selected = self.bot.select_order(first, ROW["name"], MOB)
        self.assertIs(selected, jpeg)
        request.assert_called_once_with(1.5)
        self.device.shot.assert_called_once()
        self.assertEqual(self.bot.commit_dispatch(selected, MOB, ROW["name"], 279), "pending")
        self.assertEqual(self.device.taps, [self.bot.army_row_point(ROW), s.SEND])
        self.assertFalse(self.bot.is_current_frame(selected))

    def test_incomplete_jpeg_uses_only_independently_verified_raw_quote(self):
        first, jpeg, raw, request, routes = self.prepare_jpeg_order_capture()
        self.reader.order.side_effect = lambda frame: (True, 279, None) if frame is jpeg else (True, 271, 18)
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            selected = self.bot.select_order(first, ROW["name"], MOB)
        request.assert_called_once()
        self.assertEqual(self.device.shot.call_count, 2)
        self.assertIs(selected, raw)
        self.assertFalse(self.bot.is_current_frame(jpeg))
        self.assertEqual(self.bot.commit_dispatch(raw, MOB, ROW["name"], 271), "pending")
        self.assertEqual(self.journal()["pending"]["cost"], 18)
        self.assertEqual(self.journal()["pending"]["march_seconds"], 271)

    def test_conflicting_jpeg_identity_or_difficulty_never_tries_raw_or_send(self):
        for conflict in ("target", "commander", "difficulty"):
            with self.subTest(conflict=conflict):
                first, jpeg, _, request, routes = self.prepare_jpeg_order_capture()
                if conflict == "target":
                    self.reader.sweep_target.side_effect = lambda _: (40, [121, 340])
                elif conflict == "commander":
                    self.reader.armies = lambda frame: [{**ROW, "name": "Balin"}] if frame is jpeg else [ROW]
                else:
                    self.reader.armies = lambda frame: [ROW]
                    self.reader.order_banner = lambda frame: "easy"
                with patch("capture_transport.live_screenshot_routes", return_value=routes):
                    self.assertIsNone(self.bot.select_order(first, ROW["name"], MOB))
                request.assert_called_once()
                self.device.shot.assert_called_once()
                self.assertFalse(self.bot.is_current_frame(jpeg))
                self.assertNotIn(s.SEND, self.device.taps)
                self.assertNotIn("pending", self.journal())

    def test_conflicting_jpeg_banner_tokens_do_not_become_unreadable_fallback(self):
        first, jpeg, _, request, routes = self.prepare_jpeg_order_capture()
        reader = object.__new__(s.Reader)
        reader.shared_order_ocr = True
        label = ("Evenly matched", 940, 529)
        reader.order_text = lambda frame: [label, ("Overwhelming", 1011, 518)] if frame is jpeg else [label]
        reader.read = lambda *_: [label]
        self.reader.difficulty_evidence = reader.difficulty_evidence
        self.reader.encounter_difficulty = reader.encounter_difficulty
        self.reader.order.side_effect = lambda frame: (True, 279, None) if frame is jpeg else (True, 279, 20)

        self.assertEqual(reader.difficulty_evidence(jpeg), (None, True))
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            self.assertIsNone(self.bot.select_order(first, ROW["name"], MOB))
        request.assert_called_once()
        self.device.shot.assert_called_once()
        self.assertNotIn(s.SEND, self.device.taps)
        self.assertNotIn("pending", self.journal())

    def test_conflicting_jpeg_coordinate_readings_have_no_fallback_or_send(self):
        expected, wrong = MOB[1], (121, 340)
        for narrow, broad in ((wrong, [expected]), (expected, [wrong]), (expected, [expected, wrong])):
            with self.subTest(narrow=narrow, broad=broad):
                first, jpeg, _, request, routes = self.prepare_jpeg_order_capture()
                self.reader.fast_sweep_location = lambda frame: narrow if frame is jpeg else expected
                self.reader.sweep_locations = lambda frame: broad if frame is jpeg else [expected]
                self.reader.sweep_location = lambda frame: expected

                with patch("capture_transport.live_screenshot_routes", return_value=routes):
                    self.assertIsNone(self.bot.select_order(first, ROW["name"], MOB))
                request.assert_called_once()
                self.device.shot.assert_called_once()
                self.assertNotIn(s.SEND, self.device.taps)
                self.assertNotIn("pending", self.journal())

    def test_jpeg_generation_change_cannot_fall_back_to_raw(self):
        first, _, _, request, routes = self.prepare_jpeg_order_capture()

        def changed(_timeout):
            self.device.input_generation += 1
            return b"test jpeg"

        request.side_effect = changed
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            with self.assertRaisesRegex(ControlChanged, "input generation changed"):
                self.bot.select_order(first, ROW["name"], MOB)
        self.device.shot.assert_called_once()
        self.assertNotIn("pending", self.journal())

    def test_raw_fallback_cannot_change_the_bound_display(self):
        first, _, _, request, routes = self.prepare_jpeg_order_capture()
        request.side_effect = subprocess.TimeoutExpired("fixture", 1.5)

        def capture():
            self.device.capture_id = ("42",)
            return self.device.frame

        self.device.shot.side_effect = capture
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            with self.assertRaisesRegex(ControlChanged, "capture source"):
                self.bot.select_order(first, ROW["name"], MOB)
        self.assertNotIn("pending", self.journal())

    def test_jpeg_or_raw_order_expires_before_dispatch(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                first, _, _, request, routes = self.prepare_jpeg_order_capture()
                if fallback:
                    request.side_effect = subprocess.TimeoutExpired("fixture", 1.5)
                with patch("capture_transport.live_screenshot_routes", return_value=routes):
                    selected = self.bot.select_order(first, ROW["name"], MOB)
                self.assertTrue(self.bot.is_current_frame(selected))
                self.now += 1.6
                self.assertEqual(self.bot.commit_dispatch(selected, MOB, ROW["name"], 279), "error")
                self.assertNotIn(s.SEND, self.device.taps)
                self.assertNotIn("pending", self.journal())

    def test_jpeg_decode_does_not_extend_the_frame_deadline(self):
        first, jpeg, raw, _, routes = self.prepare_jpeg_order_capture()

        def delayed_decode(payload):
            self.now += 1.6
            return jpeg

        routes["jpeg"][1].side_effect = delayed_decode
        with patch("capture_transport.live_screenshot_routes", return_value=routes):
            selected = self.bot.select_order(first, ROW["name"], MOB)
        self.assertIs(selected, raw)
        self.assertFalse(self.bot.is_current_frame(jpeg))
        self.assertNotIn(s.SEND, self.device.taps)
        self.assertNotIn("pending", self.journal())

    @unittest.skipUnless(os.getenv("RTW_Q14_JPEG_FIXTURE"), "native Q14 Army Order JPEG was not supplied")
    def test_actual_native_jpeg_selected_from_normal_entry_uses_exact_guarded_order(self):
        payload = Path(os.environ["RTW_Q14_JPEG_FIXTURE"]).read_bytes()
        image = s.cv2.imread(os.environ["RTW_Q14_JPEG_FIXTURE"])
        self.assertIsNotNone(image)
        self.prepare_jpeg_order_capture()
        self.device.frame = image
        self.device.h, self.device.w = image.shape[:2]
        self.device.sh = Mock(return_value=payload)
        self.bot.r = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.bot.cfg = {**s.CONFIG, "ocr_width": 1920}
        self.bot.is_army_screen = s.Sweeper.is_army_screen.__get__(self.bot)
        commander, mob = "Dáin Ironfoot", (40, (571, 934), "Swan Knight")
        s.write_json("plan.json", {**PLAN, "sweep": [{**PLAN["sweep"][0], "commander": commander}]})
        self.bot.reload()
        initial = self.bot.shot()
        self.bot.highlighted = lambda frame, y: frame is not initial and s.Sweeper.highlighted(frame, y)
        selected = self.bot.select_order(initial, commander, mob)
        self.assertIsNotNone(selected)
        self.device.sh.assert_called_once_with("screencap -j", timeout=1.5)
        self.assertEqual(self.device.shot.call_count, 2)  # Synthetic initial setup plus the pre-selection image.
        self.assertEqual(self.bot.commit_dispatch(selected, mob, commander, 194), "pending")
        self.assertEqual(len(self.device.taps), 2)
        self.assertEqual(self.device.taps[-1], s.SEND)
        self.assertEqual(self.journal()["pending"]["difficulty"], "evenly matched")

    def test_swipe_uses_settled_roster_geometry_to_select_commander(self):
        before = np.zeros((360, 640, 3), dtype=np.uint8)
        moving = before.copy()
        moving[159:239, 15:190] = 170
        settled = np.roll(moving, -43, axis=0)
        frames = iter((moving, settled, settled + 2))
        self.device.frame = before
        self.bot.shot()
        self.device.swipe = Mock()
        self.bot.is_army_screen = lambda frame: True
        self.reader.armies = Mock(return_value=[{**ROW, "y": 292}])
        self.bot.highlighted = lambda frame, y: False

        def wait(predicate, limit):
            for frame in frames:
                self.assertEqual(self.device.taps, [])
                self.device.frame = frame
                captured = self.bot.shot()
                if predicate(captured):
                    return captured
            return None

        self.bot.wait_for = wait
        fresh = self.bot.scroll_armies({"Another commander"})
        self.assertTrue(np.array_equal(fresh, settled + 2))
        self.reader.armies.assert_called_once()
        self.assertIs(self.reader.armies.call_args.args[0], fresh)
        self.bot.wait_for = lambda predicate, limit: None
        self.assertIsNone(self.bot.select_order(fresh, ROW["name"], MOB))
        self.assertEqual(self.device.taps, [s.pt(243, 334)])
        self.assertNotIn("pending", self.journal())

    def test_selected_rows_are_cached_only_for_the_same_captured_frame(self):
        first = self.bot.shot()
        self.reader.armies = Mock(return_value=[ROW])
        self.assertEqual(self.bot.highlighted_army_rows(first), (ROW,))
        self.assertEqual(self.bot.highlighted_army_rows(first), (ROW,))
        self.reader.armies.assert_called_once_with(first)
        self.bot.tap(s.SWEEP, verified_frame=first)
        self.assertEqual(self.bot.highlighted_army_rows(first), ())
        second = self.bot.shot()
        self.reader.armies.return_value = [{**ROW, "name": "Balin"}]
        self.assertEqual(self.bot.highlighted_army_rows(second)[0]["name"], "Balin")
        self.assertEqual(self.reader.armies.call_count, 2)

    def test_army_selection_does_not_tap_an_ambiguous_current_row(self):
        self.reader.armies = lambda frame: [ROW, {**ROW, "y": 315}]
        self.bot.highlighted = lambda frame, y: False
        self.assertIsNone(self.bot.select_order(self.bot.shot(), ROW["name"], MOB))
        self.assertEqual(self.device.taps, [])

    def test_complete_bottom_row_can_dispatch_without_scrolling(self):
        bottom = {**ROW, "y": 685}
        self.reader.armies = lambda frame: [
            {**ROW, "name": "Clipped above", "y": 112},
            bottom,
            {**ROW, "name": "Clipped below", "y": 761},
        ]
        selected = False
        self.bot.highlighted = lambda frame, y: selected and y == bottom["y"]
        self.device.swipe = Mock()
        self.device.frame = "map"
        tap = self.device.tap

        def select_bottom(*at):
            nonlocal selected
            tap(*at)
            if at == s.pt(243, 727):
                selected = True

        self.device.tap = select_bottom
        self.assertEqual(self.bot.visible_army_rows("armies"), [bottom])
        self.assertEqual(self.bot.try_send(MOB), "pending")
        self.assertEqual(self.device.taps, [s.SWEEP, s.pt(243, 727), s.SEND])
        self.device.swipe.assert_not_called()
        self.assertEqual(self.journal()["pending"]["commander"], ROW["name"])

    def test_icon_merged_three_digit_stamina_needs_matching_digits_crop(self):
        reader = object.__new__(s.Reader)
        reader.frame = None
        reader.crops = {}
        reader.ocr_seconds = reader.ocr_calls = 0
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        reader.read = Mock(return_value=[("Dáin Ironfoot", 159, 685), ("4150", 392, 720)])
        reader.ocr = Mock(return_value=SimpleNamespace(txts=("150",), scores=(.99,)))
        self.assertEqual(reader.armies(frame)[0]["stamina"], 150)
        self.assertEqual(reader.armies(frame)[0]["stamina"], 150)
        self.assertEqual(reader.ocr.call_count, 1)
        for text, score in (("130", .99), ("150", .85), ("50", .99)):
            with self.subTest(text=text, score=score):
                reader.crops.clear()
                reader.ocr.return_value = SimpleNamespace(txts=(text,), scores=(score,))
                self.assertIsNone(reader.armies(frame)[0]["stamina"])

    def test_unreadable_new_order_cannot_dispatch_a_preselection_frame(self):
        s.write_json("plan.json", {**PLAN, "sweep": [*PLAN["sweep"], {"commander": "Balin"}]})
        self.bot.reload()
        rows = [{**ROW, "name": "Balin"}, {**ROW, "name": "Isildur", "y": 315}]
        self.reader.armies = lambda frame: rows
        self.reader.sweep_target = lambda frame: self.reader.target
        self.bot.is_army_screen = lambda frame: True
        self.bot.highlighted = lambda frame, y: y == (130 if frame == "balin selected" else 315)
        self.reader.order = lambda frame: (True, 279, 20) if frame == "balin selected" else (True, None, None)
        self.device.frame = "balin selected"
        previous = self.bot.shot()

        def wait(predicate, limit):
            for _ in range(2):
                self.device.frame = "isildur selected, quote unreadable"
                frame = self.bot.shot()
                if predicate(frame):
                    return frame
            return None

        self.bot.wait_for = wait
        self.assertIsNone(self.bot.select_order(previous, "Isildur", MOB))
        self.assertIsNone(self.bot.select_order(previous, "Balin", MOB))
        self.assertEqual(self.bot.commit_dispatch(previous, MOB, "Balin", 279), "error")
        self.assertEqual(self.bot.commit_dispatch(self.bot.last_im, MOB, "Balin", 279), "error")
        self.assertEqual(self.bot.commit_dispatch(self.bot.last_im, MOB, "Isildur", 279), "error")
        self.assertEqual(self.device.taps, [s.pt(243, 357)])
        self.assertNotIn("pending", self.journal())

    def test_mutation_cannot_execute_without_the_latest_verified_frame(self):
        self.device.frame = "first quote"
        first = self.bot.shot()
        with self.assertRaisesRegex(ControlChanged, "missing or stale"):
            self.bot.tap(s.SEND, mutation=True)
        self.bot.tap(s.SWEEP, verified_frame=first)
        with self.assertRaisesRegex(ControlChanged, "missing or stale"):
            self.bot.tap(s.SEND, mutation=True, verified_frame=first)
        fresh = self.bot.shot()
        with self.assertRaisesRegex(ControlChanged, "missing or stale"):
            self.bot.tap(s.SEND, mutation=True, verified_frame=first)
        self.assertEqual(self.device.taps, [s.SWEEP])
        self.bot.tap(s.SEND, mutation=True, verified_frame=fresh)
        self.assertEqual(self.device.taps, [s.SWEEP, s.SEND])

    def test_cli_uses_fast_recognition_defaults_and_honors_connection_overrides(self):
        with patch.object(s, "Device"), patch.object(s, "Reader") as reader, \
             patch.object(s, "runner_source", return_value={"git_revision": "a" * 40}), \
             patch.object(s, "Sweeper") as sweeper, contextlib.redirect_stdout(io.StringIO()):
            sweeper.return_value.run.return_value = 0
            for settings, enabled, threads in (
                ({}, True, 4), ({"shared_order_ocr": False, "ocr_threads": 2}, False, 2),
                ({"ocr_threads": 0}, True, None),
            ):
                with self.subTest(settings=settings):
                    s.write_json("config.json", settings)
                    self.assertEqual(s.main([]), 0)
                    reader.assert_called_with(inference_threads=threads, shared_order_ocr=enabled, fast_report_ocr=True)

    def test_live_cli_never_connects_if_checkout_revision_is_invalid(self):
        with patch.object(s, "Device") as device, patch.object(s, "runner_source",
                side_effect=ValueError("revision mismatch")) as version, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(s.main(["--expect-revision", "a" * 40]), 1)
        version.assert_called_once_with(s.SOURCE_FOLDER, "a" * 40, verify_origin=True)
        device.assert_not_called()

    def test_live_cli_checks_the_published_ref_even_when_local_remote_tracking_is_current(self):
        old, newest = "a" * 40, "b" * 40

        def git(_folder, command, *args):
            if command == "status":
                return SimpleNamespace(returncode=0, stdout="")
            if command == "rev-parse":
                return SimpleNamespace(returncode=0, stdout=old)
            if command == "ls-remote":
                self.assertEqual(args, ("--exit-code", "--heads", "origin", "RTA"))
                return SimpleNamespace(returncode=0, stdout=f"{newest}\trefs/heads/RTA\n")
            self.assertEqual((command, *args), ("merge-base", "--is-ancestor", newest, old))
            return SimpleNamespace(returncode=1)

        with patch("control.git_read", side_effect=git), patch.object(s, "Device") as device, \
             contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(s.main([]), 1)
        self.assertIn("Published RTA is newer or diverged", output.getvalue())
        device.assert_not_called()

    def test_live_cli_wires_concrete_fort_driver_for_enabled_local_session(self):
        from fort_live import NativeFortTransfer

        arguments = ["--plan-file", s.P("fort-plan.json"), "--local-home", "Owner", "566", "930"]
        with patch.dict(s.os.environ, {"RTW_SWEEPER_OBSERVER": "1"}), patch.object(s, "Device"), \
             patch.object(s, "Reader"), patch.object(s, "runner_source", return_value={"git_revision": "a" * 40}), \
             patch.object(s.Sweeper, "run_local", return_value=0) as local, \
             patch.object(s.Sweeper, "run", autospec=True) as run, contextlib.redirect_stdout(io.StringIO()):
            run.side_effect = lambda bot, operation: operation()
            s.write_json("fort-plan.json", {**PLAN, "session_id": "fixture", "forts": {"enabled": True}})
            self.assertEqual(s.main(arguments), 0)
            holder = run.call_args.args[0]
            self.assertIsInstance(holder.fort_transfer_driver, NativeFortTransfer)
            self.assertEqual(holder.fort_transfer_driver.town.home, ("Owner", (566, 930)))
            local.assert_called_with("Owner", (566, 930))

            s.write_json("fort-plan.json", {**PLAN, "session_id": "fixture", "forts": {"enabled": False}})
            self.assertEqual(s.main(arguments), 0)
            self.assertIsNone(run.call_args.args[0].fort_transfer_driver)

    def test_cli_runs_only_the_scoped_maintenance_survey(self):
        s.write_json("survey.json", {"session_id": "fixture"})
        options = ["--plan-file", s.P("survey.json"), "--maintenance-home", "Owner", "566", "930"]
        with patch.dict(s.os.environ, {"RTW_SWEEPER_OBSERVER": "1"}), patch.object(s, "Device"), \
             patch.object(s, "Reader"), patch.object(s, "runner_source", return_value={"git_revision": "a" * 40}), \
             patch.object(s, "Sweeper") as sweeper, contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            bot = sweeper.return_value
            bot.run.side_effect = lambda operation: operation()
            bot.survey_maintenance.return_value = 0
            for flags, expected in ((["--survey-heal"], ("heal", None)),
                                    (["--survey-levy"], ("levy", None)),
                                    (["--return-to-map"], ("map", None)),
                                    (["--survey-recall", "Balin"], ("recall", "Balin")),
                                    (["--survey-recall", "Balin", "--recall-offer"], ("recall", "Balin"))):
                with self.subTest(flags=flags):
                    self.assertEqual(s.main([*flags, *options]), 0)
                    bot.survey_maintenance.assert_called_with(*expected, recall_offer="--recall-offer" in flags)
                    self.assertEqual(bot.run_context["mode"], expected[0] + " survey")
                    self.assertEqual(bot.maintenance_driver.home, ("Owner", (566, 930)))
            with self.assertRaises(SystemExit):
                s.main(["--survey-levy", *options, "--allow-commands"])
            with self.assertRaises(SystemExit):
                s.main(["--survey-levy", *options, "--recall-offer"])
            bot.survey_refill.return_value = 0
            flags = ["--survey-refill", "Dáin Ironfoot", "--survey-refill-stock", "Guardians"]
            self.assertEqual(s.main([*flags, *options]), 0)
            bot.survey_refill.assert_called_once_with("Dáin Ironfoot", "Guardian")
            with self.assertRaises(SystemExit):
                s.main(["--survey-levy", "--survey-refill-stock", "Guardian", *options])
            self.assertEqual(bot.run.call_count, 6)

    def test_live_cli_never_connects_if_launcher_points_at_another_checkout(self):
        actual = {"git_revision": "a" * 40, "source_sha256": "b" * 64,
                  "checkout": str(s.SOURCE_FOLDER), "python": sys.executable}
        expected = {**actual, "checkout": "other checkout"}
        with patch.dict(s.os.environ, {"RTA_LAUNCH_SOURCE": json.dumps(expected)}), \
             patch.object(s, "Device") as device, patch.object(s, "runner_source", return_value=actual), \
             contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(s.main(["--expect-revision", actual["git_revision"]]), 1)
        self.assertIn("differs from the open RTA launcher", output.getvalue())
        device.assert_not_called()

    def test_activity_report_records_exact_plan_updates_under_one_process(self):
        self.bot.run_id = "runner-fixture"
        self.bot.run_context = {"config_sha256": "test config"}
        for limit in (3, None):
            plan = {**PLAN, "session_id": "same-session", "selection": {"max_concurrent": limit}}
            s.write_json("plan.json", plan)
            self.bot.reload()
            self.bot.report("waiting")
            report = read_object(s.P("report.json"), {})
            self.assertEqual(report["run_id"], "runner-fixture")
            self.assertEqual(report["session_id"], "same-session")
            self.assertEqual(report["effective_plan"], plan)
            self.assertEqual(report["effective_plan_revision"], s.plan_revision(plan))
            self.assertEqual(report["requested_concurrency"], limit)

    def test_fallback_commander_requires_a_new_highlight_after_unreadable_quote(self):
        s.write_json("plan.json", {**PLAN, "sweep": [*PLAN["sweep"], {"commander": "Balin"}]})
        self.bot.reload()
        balin = {**ROW, "name": "Balin"}
        isildur = {**ROW, "y": 315}
        self.reader.armies = lambda frame: [balin, isildur]
        self.reader.sweep_target = lambda frame: self.reader.target
        self.bot.is_army_screen = lambda frame: frame in ("balin selected", "isildur selected")
        self.bot.highlighted = lambda frame, y: y == (130 if frame == "balin selected" else 315)
        self.reader.order = lambda frame: (True, 279, 20) if frame == "balin selected" else (True, None, None)
        self.bot.travel_observations["isildur", *MOB[1]] = 200, self.now
        self.bot.leave_army_search = lambda frame: None
        choose_balin, choose_isildur = s.pt(243, 172), s.pt(243, 357)
        tap = self.device.tap

        def tap_without_balin_transition(*coords):
            tap(*coords)
            if coords == s.SWEEP:
                self.device.frame = "balin selected"
            if coords == choose_isildur:
                self.device.frame = "isildur selected"

        self.device.tap = tap_without_balin_transition
        self.device.frame = "map"
        self.assertEqual(self.bot.try_send(MOB), "unreadable")
        self.assertEqual(self.device.taps, [s.SWEEP, choose_isildur, choose_balin])
        self.assertNotIn("pending", self.journal())

    def test_empty_upper_bound_prevents_requerying_a_lower_bound_at_the_same_origin(self):
        self.bot.low = 30
        origin = FIXTURE_HOME
        self.bot.last_im = (40, origin, None, None)
        self.bot.frame_current = True
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame
        checked = []

        def search_once(before):
            checked.append(before)
            return (*before[:2], 0, 0)

        self.bot.search_once = search_once
        self.bot.step_down = lambda level: self.fail("A verified empty query cannot justify lowering the bound")
        self.assertIsNone(self.bot.probe("current", 40))
        self.assertIsNone(self.bot.probe("current", 35))
        self.bot.last_im = (35, origin, None, None)
        self.assertIsNone(self.bot.probe("current", 35))
        next_origin = (FIXTURE_HOME[0] + 1, FIXTURE_HOME[1])
        self.bot.last_im = (35, next_origin, None, None)
        self.assertIsNone(self.bot.probe("current", 35))
        self.assertEqual(checked, [(40, origin, None, None), (35, next_origin, None, None)])

    def test_due_native_search_can_refresh_an_empty_scope_before_its_geometry_cache_expires(self):
        origin = FIXTURE_HOME
        empty = (45, origin, None, 0)
        self.device.frame = empty
        self.reader.screen = lambda frame: "search"
        self.reader.panel = lambda frame: frame
        self.bot.empty_search_scopes[(origin, 45)] = self.now
        self.bot.search_once = Mock(return_value=(45, origin, 1, 2))

        self.now += s.SEARCH_RETRY_SECONDS - 1
        self.bot.shot()
        self.assertIsNone(self.bot.probe("current", 45))
        self.bot.search_once.assert_not_called()

        self.now += 1
        self.bot.shot()
        self.assertEqual(self.bot.probe("current", 45), (45, 2))
        self.bot.search_once.assert_called_once_with(empty)

    def test_card_level_can_be_below_search_bound_but_must_meet_plan_minimum(self):
        scope = (40, (1059, 1217), 1, 1)
        card = (35, (121, 340), "Fallen")
        self.device.frame = scope
        self.reader.panel = lambda frame: frame
        self.reader.card = lambda frame: card
        self.bot.low = 40
        self.assertEqual(list(self.bot.search_candidates("current", scope, set())), [])
        self.bot.low = 35
        self.assertEqual(list(self.bot.search_candidates("current", scope, set())), [card])

    def test_current_troop_floor_ignores_archived_unknown_losses(self):
        self.bot.plan = validate_plan({**PLAN, "sweep": [{**PLAN["sweep"][0], "min_troops": 6000}]})
        self.bot.journal["receipts"] = [{"commander": "Isildur", "loss_review_pending": True,
                                        "binding": self.bot.binding}]
        self.assertEqual(self.bot.check_row(ROW)[1], "current troop count unreadable")
        self.assertEqual(self.bot.check_row({**ROW, "troop_count": 5999})[1],
                         "current troop count below the plan minimum")
        self.assertEqual(self.bot.check_row({**ROW, "troop_count": 6000})[1], "")

    def test_exact_troop_counts_ignore_other_rows_and_reject_unstable_geometry(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = [("3.321", 260, 259), ("3,159", 381, 259), ("150", 392, 162),
                  ("7,090", 316, 630)]
        self.assertEqual(reader.army_troop_counts(None, tokens, 128), (3321, 3159))
        self.assertEqual(reader.army_troop_counts(None, tokens, 499), (7090,))
        self.assertIsNone(reader.army_troop_counts(None, tokens, 685))
        self.assertIsNone(reader.army_troop_counts(None, [*tokens, ("3,159", 389, 260)], 128))

    def test_army_roster_reads_three_joined_slot_counts_independently(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = lambda *args: [
            ("32 Gandalf the Grey", 165, 547), ("52,225", 257, 581), ("150", 394, 581),
            ("1,9001,9001,900", 313, 677),
        ]
        for middle, expected in (("1,900", 5700), ("1,800", None), (None, None)):
            with self.subTest(middle=middle), patch.object(
                reader, "read_fixed_line", side_effect=["1,900", middle, "1,900"]
            ) as read_slot:
                row, = reader.armies("retained Grey army frame")
                self.assertEqual((row["name"], row["stamina"], row["troop_count"]),
                                 ("Gandalf the Grey", 150, expected))
                self.assertEqual(read_slot.call_count, 3)
                boxes = [call.args[1] for call in read_slot.call_args_list]
                self.assertTrue(all(a[2] <= b[0] for a, b in zip(boxes, boxes[1:])))

    def test_army_roster_recovers_shield_prefix_without_counting_partial_total(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = lambda *args: [
            ("45 Gandalf the White", 170, 128), ("3,500", 262, 260), ("i3,400", 362, 259),
        ]
        for narrow, expected in (("3,400", 6900), ("3,100", None), (None, None)):
            with self.subTest(narrow=narrow), patch.object(
                reader, "read_fixed_line", return_value=narrow
            ) as read_slot:
                row, = reader.armies("retained White army frame")
                self.assertEqual(row["troop_count"], expected)
                read_slot.assert_called_once()

    def test_army_scroll_endpoint_leaves_from_the_current_frame_and_preserves_search(self):
        s.write_json("plan.json", {**PLAN, "sweep": [*PLAN["sweep"],
                                                   {"commander": "Balin"}, {"commander": "Gimli"}]})
        self.bot.reload()
        self.device.frame = "map"
        self.reader.screen = lambda frame, fast=True: "armies" if frame == "scroll endpoint" else frame
        self.reader.armies = lambda _: [{**ROW, "stamina": 0},
                                       {**ROW, "name": "Balin", "y": 302, "stamina": 0}]
        tap = self.device.tap

        def return_to_search(x, y):
            tap(x, y)
            if (x, y) == s.BACK:
                self.device.frame = "search"

        def reach_endpoint(*_args, **_kwargs):
            self.device.frame = "scroll endpoint"
            self.bot.shot()
            return None

        self.device.tap = return_to_search
        self.bot.scroll_armies = Mock(side_effect=reach_endpoint)

        self.assertEqual(self.bot.try_send(MOB), "busy")
        self.bot.scroll_armies.assert_called_once()
        self.assertEqual(self.device.taps, [s.SWEEP, s.BACK])
        self.assertEqual(self.bot.last_im, "search")
        self.assertIsNone(self.journal().get("pending"))

    def test_clipped_troop_count_allows_one_scroll_before_commander_evaluation(self):
        s.write_json("plan.json", {**PLAN, "sweep": [{**PLAN["sweep"][0], "min_troops": 6000}]})
        self.bot.reload()
        self.device.frame = "map"
        self.reader.armies = lambda frame: ([{**ROW, "troop_count": 6294}] if frame == "settled" else
                                            [{**ROW, "y": 686, "troop_count": None}])
        self.bot.scroll_armies = Mock(return_value="settled")
        self.bot.select_order = Mock(return_value="settled")
        self.bot.commit_dispatch = Mock(return_value="pending")

        self.assertEqual(self.bot.try_send(MOB), "pending")

        self.bot.scroll_armies.assert_called_once_with({"Isildur"}, up=False, needed_counts={"isildur"})
        self.bot.select_order.assert_called_once_with("settled", "Isildur", MOB, travel_limit=300)
        self.bot.commit_dispatch.assert_called_once_with("settled", MOB, "Isildur", 279)

    def test_repeated_coordinates_scan_each_native_index_once(self):
        origin = (1059, 1217)
        frames = iter([(40, origin, index, 4) for index in (2, 3, 4)])
        self.reader.card = lambda frame: MOB
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.device.frame = (40, origin, 1, 4)

        def advance(panel, *, same_count):
            self.device.frame = next(frames)
            return self.bot.shot()

        self.bot.search_once = advance
        self.assertEqual(list(self.bot.search_candidates("home", (40, origin, 1, 4), set())), [MOB])
        self.assertEqual(self.device.taps, [s.MOB] * 4)
        self.assertEqual(self.bot.reused_search_skips, 3)

    def test_repeated_draw_target_advances_to_a_distinct_candidate_without_focusing_the_army(self):
        origin, busy = FIXTURE_HOME, [121, 340]
        order = {"commander": "Balin", "coordinates": busy, "binding": self.bot.binding,
                 "attempted_at": TIME - 90, "eta_at": TIME - 30, "engaged_until": TIME + 270,
                 "report_checked_at": None}
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.reader.tracked_names_at_search_focus = lambda frame: {"balin"} if frame[2] < 3 else set()
        self.reader.card = lambda frame: MOB
        self.bot.journal["marches"] = [order]
        self.device.frame = first = (40, origin, 1, 3)
        self.bot.shot()

        def advance(scope):
            self.device.frame = scope
            self.bot.shot()
            return scope

        self.bot.restore_search_index = Mock(side_effect=advance)
        self.assertEqual(list(self.bot.search_candidates("home", first, set())), [MOB])
        self.assertEqual([call.args[0][2] for call in self.bot.restore_search_index.call_args_list], [2, 3])
        self.assertEqual(self.device.taps, [s.MOB])
        self.assertEqual(self.bot.report_due_at(order), TIME + 268)

    def test_native_result_budget_comes_from_the_game(self):
        first = (40, FIXTURE_HOME, 1, 43)
        index = 1

        def advance(scope):
            nonlocal index
            index = scope[2]
            return scope

        self.bot.restore_search_index = advance
        self.bot.open_search_candidate = lambda scope: (40, (100 + index, 340), MOB[2])
        self.assertEqual([mob[1] for mob in self.bot.search_candidates("home", first, set())],
                         [(100 + slot, 340) for slot in range(1, 44)])
        self.assertEqual(self.bot.search_remaining, 0)

    @unittest.skipUnless(os.getenv("RTW_ENGAGEMENT_REPLAY_DIR"), "saved engagement frames were not supplied")
    def test_saved_army_rows_preserve_king_identity_and_distinguish_fighting_from_returning(self):
        root = Path(os.environ["RTW_ENGAGEMENT_REPLAY_DIR"])
        reader = s.Reader(2, shared_order_ocr=True)
        for number in (13, 14, 18, 22):
            with self.subTest(frame=number):
                frame = s.cv2.imread(str(root / f"army-frame-{number}.jpg"))
                rows = {s.plain(row["name"]): row for row in reader.armies(frame)}
                if number in (13, 14):
                    king = rows["aragorn ii, king of men"]
                    self.assertEqual((king["power"], king["stamina"]), (52950, 150))
                else:
                    timers = {name: reader.army_fight_seconds(frame, rows[name])
                              for name in ("gandalf the white", "balin", "dain ironfoot")}
                    expected = (70, 233) if number == 18 else (65, 228)
                    self.assertEqual(tuple(timers.values()), (*expected, None))

    def test_watchdog_never_repeats_a_timed_out_input(self):
        with self.assertRaises(s.ScreenStalled), self.bot.watch_screen("army selection", 8):
            self.now += 9
            self.bot.tap(s.SEND)
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.bot.last_watchdog["phase"], "army selection")
        self.assertEqual(self.bot.last_watchdog["elapsed_seconds"], 9)
        self.assertIsNone(self.bot.watch_phase)

    def test_waiting_army_yields_for_already_due_report(self):
        self.bot.to_map = lambda: "map"
        self.bot.journal["marches"] = [{"eta_at": self.now - 1, "binding": self.bot.binding}]
        naps = []
        self.bot.nap_until_work = naps.append
        self.bot.hold(MOB)
        self.assertEqual(naps, [0])
        self.assertTrue(self.bot.state.endswith("next check in 0s"))
        self.assertEqual(self.device.taps, [])

    def test_recovery_does_not_tap_an_unrecognized_screen(self):
        self.device.frame = "unknown"
        self.assertIsNone(self.bot.leave_known_screen(self.bot.shot()))
        self.assertEqual(self.device.taps, [])

    def test_input_invalidates_cached_ocr_before_any_device_operation(self):
        observed = []
        self.reader.invalidate = lambda: observed.append("cleared")
        self.bot.input(lambda: observed.append("operation"))
        self.assertEqual(observed, ["cleared", "operation"])

    def test_observer_links_known_frames_to_one_guarded_input(self):
        with patch.dict(os.environ, {"RTW_SWEEPER_OBSERVER": "1"}):
            bot = self.make_bot()
        self.addCleanup(bot.observer.close)
        frames = iter([np.zeros((60, 90, 3), dtype=np.uint8), np.ones((60, 90, 3), dtype=np.uint8)])
        self.device.shot = lambda: next(frames)
        bot.observe_scene(bot.shot(), "map")
        bot.tap(s.SEARCH)
        bot.observe_scene(bot.shot(), "search")
        self.assertTrue(bot.observer.close())
        events = [json.loads(line) for line in bot.observer.events.read_text().splitlines()]
        action, = [event for event in events if event["kind"] == "input"]
        before = next(event for event in events if event.get("scene") == "map")
        after = next(event for event in events if event.get("scene") == "search")
        self.assertEqual(action["frame"], before["seq"])
        self.assertEqual(after["after_input"], action["input_id"])
        self.assertEqual(self.device.taps, [s.SEARCH])

    def test_observer_rejection_before_send_releases_unsent_dispatch(self):
        feed = Mock()
        feed.permit_input.return_value = False
        self.bot.observer = feed
        with self.assertRaises(s.ObserverUnavailable):
            self.commit()
        feed.permit_input.assert_called_once_with(None, self.bot.trace_epoch + 1)
        self.assertEqual(self.device.taps, [])
        self.assertIsNone(self.journal()["pending"])

    def test_observer_loss_after_send_stops_with_original_pending_dispatch(self):
        feed = Mock()
        observation = {"run_id": "replay", "gap": None}
        feed.status.side_effect = lambda: observation.copy()
        feed.permit_input.side_effect = lambda phase, frame: observation["gap"] is None

        def publish(kind, **evidence):
            if kind == "input":
                observation["gap"] = {"kind": "observer_gap", "dropped_total": 1,
                                      "latest_by_kind": {"input": evidence}}
                return False
            return True

        feed.event.side_effect = publish
        self.bot.observer = feed
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.bot.cycle = Mock(side_effect=AssertionError("new work after observer loss"))
        self.assertEqual(self.bot.run(), 1)
        self.bot.cycle.assert_not_called()
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertEqual(self.journal()["pending"], pending)
        report = read_object(s.P("report.json"), {})
        self.assertEqual(report["state"], "stopped: observer evidence incomplete")
        self.assertEqual(report["observer"]["gap"]["dropped_total"], 1)
        self.assertEqual(report["pending_dispatch"], pending)

    def test_observer_overflow_after_send_preserves_the_intent_and_blocks_further_inputs(self):
        with patch.dict(os.environ, {"RTW_SWEEPER_OBSERVER": "1"}):
            bot = self.make_bot()
        entered, release = Event(), Event()
        observer = bot.observer
        capture = observer._capture
        frame = np.zeros((60, 90, 3), dtype=np.uint8)
        self.device.shot = lambda: frame
        self.reader.screen = lambda im, **kwargs: "armies"
        self.reader.sweep_target = lambda im: self.reader.target

        def slow_capture(*args):
            entered.set()
            if not release.wait(5):
                raise ValueError("test gate did not release")
            return capture(*args)

        tap = self.device.tap

        def backed_up_transport(*position):
            tap(*position)
            self.assertEqual(self.journal()["pending"]["commander"], "Isildur")
            while not observer.queue.full():
                observer.event("timing", stage="capture", elapsed_ms=1)

        self.device.tap = backed_up_transport
        with patch.object(observer, "_capture", side_effect=slow_capture):
            try:
                bot.shot()
                self.assertTrue(entered.wait(5))
                self.assertEqual(bot.commit_dispatch(frame, MOB, "Isildur", 279), "pending")
                bot.shot()
                self.assertEqual(self.device.taps, [s.SEND])
                intent = self.journal()["pending"]
                self.assertEqual(intent["commander"], "Isildur")
                with self.assertRaises(s.ObserverUnavailable):
                    bot.tap(s.SEARCH)
                self.assertEqual(self.device.taps, [s.SEND])
            finally:
                release.set()
                self.assertTrue(observer.close())

        self.assertEqual(bot.run(), 1)
        status = read_object(s.P("report.json"), {})
        self.assertEqual(status["state"], "stopped: observer evidence incomplete")
        self.assertEqual(status["pending_dispatch"], intent)
        gap = status["observer"]["gap"]
        self.assertEqual(gap["latest_by_kind"]["input"]["result"], "sent")
        self.assertEqual(gap["latest_by_kind"]["input"]["input_id"], gap["latest_by_kind"]["frame"]["after_input"])

    def test_cycle_keeps_same_emulator_receipt_when_its_adapter_is_unavailable(self):
        from test_maintenance_flow import FixtureDriver, PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        self.path = Path(s.P("maintenance_receipts.json"))
        self.clock = TIME
        driver = FixtureDriver(self, "training", TRAINING, None)
        s.write_json("plan.json", {"session_id": "test", "training": MAINTENANCE_PLAN["training"]})
        self.bot.maintenance_driver = driver
        self.bot.cycle()
        self.assertIsNotNone(self.bot.maintenance.pending)
        restarted = self.make_bot()
        pending = restarted.maintenance.pending
        restarted.cycle()
        self.assertFalse(restarted.finished_once)
        self.assertEqual(restarted.maintenance.pending, pending)
        self.assertEqual(self.device.taps, [])
        restarted.maintenance_driver = driver
        driver.frame = TRAINING_PROOF
        restarted.cycle()
        self.assertIsNotNone(restarted.maintenance.pending)
        self.assertEqual(restarted.maintenance.pending["receipt_misses"], 1)
        self.now = restarted.maintenance.pending["receipt_retry_at"]
        restarted.cycle()
        report = read_object(s.P("report.json"), {})
        self.assertEqual(report["maintenance"]["training"]["units_submitted"], {"Militia": 4})
        self.assertEqual(report["maintenance"]["training"]["spend"], {"grain": 12})
        self.assertEqual(driver.inputs, ["training"])

    def test_pending_training_without_adapter_leaves_current_reports_and_ready_sweeps_enabled(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING

        slot = ("training", "upper_left")
        plan = {**PLAN, "session_id": "initial", "training": MAINTENANCE_PLAN["training"]}
        s.write_json("plan.json", plan)
        self.bot.reload()
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: None})
        self.assertEqual(self.bot.maintenance.step("training", self.bot.plan, self.bot.revision, driver,
                                                  self.bot.action_allowed, subject=slot[1]),
                         "pending maintenance has no exact receipt")
        pending_training = self.bot.maintenance.pending
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 82}
        self.bot.save_journal(None, [], marches=[order])
        self.now = order["eta_at"]
        self.device.serial = "different emulator"
        wrong_emulator = self.make_bot()
        wrong_emulator.cycle()
        self.assertEqual(wrong_emulator.state, "pending maintenance belongs to another emulator")
        self.assertEqual(self.device.taps, [s.SEND])
        self.device.serial = "fixture"
        restarted = self.make_bot()
        self.device.frame = "map"
        self.reader.current_sweep_finished = lambda frame, march: frame == "map" and march == order
        restarted.check_reports = Mock(return_value=True)
        restarted.candidates = Mock(return_value=(MOB,))
        restarted.cycle()
        restarted.check_reports.assert_called_once()
        restarted.candidates.assert_not_called()
        held_order, = restarted.journal["marches"]
        self.assertEqual(held_order["report_checked_at"], self.now)
        restarted.save_journal(None, [], marches=[])
        next_mob = 40, (121, 340), "Marshal"
        self.reader.card = lambda frame: next_mob if frame == "map" else None
        self.reader.target = (40, [121, 340])
        restarted.candidates.return_value = (next_mob,)
        restarted.cycle()
        self.assertEqual(self.device.taps, [s.SEND, s.SWEEP, s.SEND])
        self.assertEqual(restarted.maintenance.pending, pending_training)
        self.assertEqual(driver.inputs, [slot])

    def test_underfilled_first_commander_does_not_block_dispatching_the_next_ready_army(self):
        plan = {**PLAN, "session_id": "fill-priority",
                "sweep": [{**PLAN["sweep"][0], "commander": name, "min_troops": 300}
                          for name in ("Balin", "Isildur")],
                "refill": {"enabled": True, "reserves": {"Militia": 4}, "max_units_per_session": 6}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.device.frame = "map"
        self.reader.armies = lambda _: [{**ROW, "name": "Balin", "y": 230, "troop_count": 250},
                                        {**ROW, "troop_count": 500}]
        driver = RoutingMaintenanceDriver(self, {("refill", "balin"): None}, {})
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: (MOB,)
        self.bot.cycle()
        self.assertEqual(self.device.taps, [s.SWEEP, s.SEND])
        self.assertEqual(self.journal()["pending"]["commander"], "Isildur")
        self.assertEqual(self.bot.cmd["Balin"]["waiting_for"], "current troop count below the plan minimum")
        self.assertEqual(driver.observations, [])

    def test_changed_native_army_is_rechecked_before_send_without_blocking_other_armies(self):
        plan = {**PLAN, "session_id": "native-refill-priority",
                "sweep": [{**PLAN["sweep"][0], "commander": name, "min_troops": 1}
                          for name in ("Balin", "Isildur")]}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.device.frame = "map"
        reduced = {**ROW, "name": "Balin", "y": 230, "troop_count": 80}
        healthy = {**ROW, "troop_count": 500}
        self.reader.armies = lambda _: [reduced, healthy]
        driver = RoutingMaintenanceDriver(self, {("refill", "balin"): None}, {})
        driver.native_refill = True
        self.bot.maintenance_driver = driver
        schedule = self.bot.maintenance.updated_schedule(
            plan["session_id"], self.bot.revision, "refill", "balin", self.now,
            "army already at full command", full_troops=500)
        self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})
        self.bot.candidates = lambda _: (MOB,)
        self.bot.cycle()
        self.assertEqual(self.device.taps, [s.SWEEP, s.SEND])
        self.assertEqual(self.journal()["pending"]["commander"], "Isildur")
        self.assertEqual(self.bot.cmd["Balin"]["waiting_for"], "current army needs its due refill check")
        self.assertEqual(driver.observations, [])

        self.bot.save_journal(None, [])
        self.device.frame = "armies"
        self.reader.armies = lambda _: [reduced]
        self.bot.highlighted_army_rows = Mock(return_value=[reduced])
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), MOB, "Balin", 279), "maintenance")
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.device.taps, [s.SWEEP, s.SEND])
        schedule = self.bot.maintenance.updated_schedule(
            plan["session_id"], self.bot.revision, "refill", "balin", self.now + 120,
            "existing formation reserves unavailable; needs exact Outfit")
        self.bot.maintenance.save({**self.bot.maintenance.data, "schedule": schedule})
        self.assertFalse(self.bot.refill_due_before_sweep("Balin"))

    def test_hybrid_sweep_hands_verified_auto_candidate_to_refill_before_send_across_restart(self):
        from test_maintenance_flow import REFILL, REFILL_PROOF

        self.assertEqual(self.commit(), "pending")
        self.now += 100
        self.assertTrue(self.bot.check_reports())
        plan = {"session_id": "hybrid", "selection": {"include": ["Balin"], "exclude": ["Bilbo"],
                "auto_fill": True, "max_total_commanders": 2},
                "safety": {"allowed_difficulties": ["Evenly matched"], "min_verified_battles": 1,
                           "min_supported_win_percent": 10, "max_losses_per_battle": 25},
                "refill": {"enabled": True, "reserves": {"Militia": 4}, "max_units_per_session": 6},
                "troops": {"manual": {"Militia": 4}, "commanders": {"Isildur": {"manual": {"Militia": 5}}}}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.device.frame = "armies"
        self.reader.row = {**ROW, "troop_count": 6}
        mob = 40, (121, 340), "Marshal"
        self.reader.target = (40, [121, 340])
        self.reader.card = lambda frame: mob if frame == "map" else None
        driver = RoutingMaintenanceDriver(self, {("refill", "isildur"): {**REFILL, "commander": "Isildur"}},
                                         {("refill", "isildur"): {**REFILL_PROOF, "commander": "Isildur"}})
        self.bot.maintenance_driver = driver
        self.assertEqual(self.bot.maintenance_roster()["verified_auto"], set())
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), mob, "Isildur", 279), "maintenance")
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertFalse(self.journal()["pending"])
        self.assertEqual(self.bot.session()["refill_reservations"], ["isildur"])
        restarted = self.make_bot()
        restarted.maintenance_driver = driver
        restarted.find = lambda _: iter([mob])
        self.device.frame = "map"

        def leave_army(_):
            self.device.frame = "map"
            return restarted.shot()

        restarted.leave_army_search = leave_army
        self.assertEqual(restarted.maintenance_roster()["verified_auto"], {"isildur"})
        self.assertIn("limit", s.roster_status(restarted.plan, restarted.commander_reservations(), "Faramir"))
        restarted.cycle()
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(driver.inputs, [("refill", "isildur")])
        self.assertEqual(driver.observations[:2], [("refill", "balin"), ("refill", "isildur")])
        self.assertEqual(restarted.maintenance.data["receipts"][0]["allocation"], {"militia": 3})
        restarted.cycle()
        self.assertEqual(self.device.taps, [s.SEND, s.SWEEP, s.SWEEP, s.SEND])
        self.assertEqual(self.journal()["pending"]["commander"], "Isildur")
        returned = self.make_bot()
        returned.maintenance_driver = driver
        self.now += 100
        self.reader.battle_detail = lambda _: {"commander": "Isildur", "coordinates": [121, 340],
                                              "level": 40, "reported_at": self.now}
        self.assertTrue(returned.check_reports())
        self.assertEqual(returned.qualify_refill("Isildur"), "maintenance")
        s.write_json("plan.json", {**plan, "plan_id": "changed"})
        restarted.reload()
        self.assertEqual(restarted.maintenance_roster()["verified_auto"], set())

    def test_full_native_army_does_not_reopen_until_a_new_army_count(self):
        session = "full-native-army"
        s.write_json("plan.json", {**PLAN, "session_id": session, "selection": {"include": ["Isildur"]}})
        self.bot.reload()
        key = ("refill", "isildur")
        full = {"native": True, "in_town": True, "commander": "Isildur", "command_used": 12, "capacity": 12,
                "troop_count": 1200, "reason": "army already at full command", "retry_seconds": 300}
        driver = RoutingMaintenanceDriver(self, {key: full}, {})
        driver.native_refill = True
        self.bot.maintenance_driver = driver

        self.bot.handle_maintenance()
        self.assertEqual(driver.observations, [key])
        self.now += 301
        restarted = self.make_bot()
        restarted.maintenance_driver = driver
        restarted.handle_maintenance()
        self.assertEqual(driver.observations, [key])
        self.assertIsNone(restarted.next_maintenance_check)
        self.assertEqual(restarted.qualify_refill("Isildur"), None)

        restarted.check_row({**ROW, "troop_count": 1200})
        restarted.check_row({**ROW, "troop_count": None})
        restarted.handle_maintenance()
        self.assertEqual(driver.observations, [key])
        restarted.check_row({**ROW, "troop_count": 1190})
        self.assertEqual(restarted.qualify_refill("Isildur"), "maintenance")
        driver.previews[key] = {**full, "command_used": 11, "troop_count": 1190,
                                "reason": "reserve unavailable"}
        restarted.handle_maintenance()
        self.assertEqual(driver.observations, [key, key])
        entry = restarted.maintenance.next_check(session, restarted.revision, *key)
        self.assertNotIn("full_troops", entry)
        self.assertEqual(driver.inputs, [])

    def test_empty_army_can_schedule_refill_before_any_combat_quote(self):
        from test_maintenance_flow import REFILL

        plan = {**PLAN, "session_id": "empty-army",
                "refill": {"enabled": True, "reserves": {"Militia": 4}, "max_units_per_session": 6}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.maintenance_driver = RoutingMaintenanceDriver(self, {("refill", "isildur"): REFILL}, {})
        self.reader.row = {**ROW, "troop_count": 0, "power": 0}
        self.reader.order = Mock(side_effect=AssertionError("A refill does not require a combat quote"))
        self.device.frame = "map"
        self.assertEqual(self.bot.try_send(MOB), "maintenance")
        self.assertEqual(self.device.taps, [s.SWEEP])
        self.assertEqual(self.bot.session()["refill_reservations"], ["isildur"])
        self.assertIsNone(self.journal()["pending"])

    def test_legacy_outfit_keeps_exact_quantity_without_opening_or_saving_a_draft(self):
        order = {"commander": "Isildur", "units": {"Guardians": 100}}
        s.write_json("plan.json", {**PLAN, "outfit": [order]})
        self.bot.reload()
        self.bot.open_army_screen = Mock(side_effect=AssertionError("legacy Outfit must not be opened"))
        self.bot.do_outfits()
        self.bot.do_outfits()
        _, reason = self.bot.check_row(ROW, MOB)
        self.assertEqual(reason, "legacy outfit requires verified exact refill")
        self.assertEqual(s.load_plan()["outfit"], [order])
        action = self.bot.action_status(set(), {}, self.now, False)["outfit"]
        self.assertEqual(action["state"], "Unavailable")
        self.assertFalse(action["supported"])
        self.assertEqual(self.device.taps, [])

    def test_recall_scheduler_uses_latest_bound_return_and_never_the_in_town_roster(self):
        plan = {"session_id": "returning",
                "selection": {"mode": "auto", "exclude": ["Balin"], "max_total_commanders": None,
                              "auto": {"min_level": 40, "max_level": 45, "min_troops": 1}},
                "safety": {"allowed_difficulties": ["Evenly matched"], "max_defender_power": 60000,
                           "min_power_percent_of_defender": 100},
                "recall_speedups": {"enabled": True, "min_remaining_seconds": 60, "max_item_seconds": 60,
                                    "priorities": ["Return 1m"], "keep_items": 3, "max_items_per_session": 1}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        order = {"commander": "Isildur", "attempted_at": self.now - 100, "home": list(FIXTURE_HOME),
                 "coordinates": [120, 340], "binding": self.bot.binding, "session_id": "returning",
                 "eta_at": self.now - 10, "march_seconds": 90}
        finished = {**order, "report_checked_at": self.now - 10}
        self.bot.journal["marches"] = [finished,
                                      {**finished, "commander": "Balin"},
                                      {**finished, "commander": "Faramir", "home": [1, 2]},
                                      {**order, "commander": "Aragorn", "eta_at": self.now + 5}]
        self.assertEqual(self.bot.maintenance_roster()["verified_auto"], set())
        self.assertEqual(self.bot.current_return_routes(), {"isildur": {"origin": [120, 340],
                                                                       "destination": list(FIXTURE_HOME)}})
        driver = RoutingMaintenanceDriver(self, {("recall_speedup", "isildur"): None}, {})
        self.bot.maintenance_driver = driver
        self.assertFalse(self.bot.handle_maintenance())
        self.assertEqual(driver.observations, [("recall_speedup", "isildur")])
        self.assertEqual(driver.inputs, [])
        self.bot.journal["marches"].append({**order, "attempted_at": self.now - 5})
        self.assertEqual(self.bot.current_return_routes(), {})

    def test_due_maintenance_is_serviced_after_an_eligible_sweep_then_a_natural_idle(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING

        plan = {**PLAN, "session_id": "one-visit", "training": MAINTENANCE_PLAN["training"],
                "apothecary": {**MAINTENANCE_PLAN["apothecary"], "speedups": {"enabled": False}}}
        s.write_json("plan.json", plan)
        treatment_at = self.now + 90
        healing = {"job": {"id": "heal-1", "state": "busy", "job_id": "active", "remaining_seconds": 90}}
        driver = RoutingMaintenanceDriver(self, {("heal", None): healing, ("training", "upper_left"): TRAINING}, {})
        driver.one_visit_per_cycle = True
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: (MOB,)
        with patch.object(self.bot, "try_send", return_value="pending") as dispatch:
            self.bot.cycle()
        dispatch.assert_called_once_with(MOB)
        self.assertEqual(driver.observations, [])
        self.bot.candidates = lambda _: ()
        self.bot.wait_after_search = Mock()
        self.bot.cycle()
        self.assertEqual(driver.observations, [("heal", None)])
        self.assertEqual(driver.inputs, [])
        self.assertEqual(self.bot.maintenance.next_check("one-visit", self.bot.revision, "heal", None)["at"], treatment_at)

    def test_rejected_training_preview_defers_the_queue_and_continues_after_verified_map_recovery(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING

        s.write_json("plan.json", {**PLAN, "session_id": "deferred-training", "training": MAINTENANCE_PLAN["training"]})
        slot = ("training", "upper_left")
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {})
        driver.one_visit_per_cycle = True
        driver.submit = Mock(side_effect=s.InputNotInvoked("Verified input frame is missing or stale"))
        driver.return_to_sweep = Mock(return_value=False)
        driver.recover_to_sweep = Mock(return_value=True)
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: ()
        self.bot.wait_after_search = Mock()
        with patch.object(self.bot, "try_send", return_value="pending") as dispatch:
            self.bot.cycle()
            dispatch.assert_not_called()
            self.bot.candidates = lambda _: (MOB,)
            self.bot.cycle()
        dispatch.assert_called_once_with(MOB)
        driver.recover_to_sweep.assert_called_once_with()
        driver.submit.assert_called_once()
        self.assertIsNone(self.bot.maintenance.pending)
        self.assertEqual(self.device.taps, [])
        check = self.bot.maintenance.next_check("deferred-training", self.bot.revision, *slot)
        self.assertEqual(check["at"], self.now + 120)
        self.assertIn("before submission", check["reason"])

    def test_live_cycle_defers_training_before_a_current_sweep_return(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING

        s.write_json("plan.json", {**PLAN, "session_id": "training-return", "training": MAINTENANCE_PLAN["training"]})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 80}
        self.bot.save_journal(None, [], marches=[order])
        self.now = order["eta_at"] - 1
        driver = RoutingMaintenanceDriver(self, {("training", "upper_left"): TRAINING}, {})
        driver.one_visit_per_cycle = True
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: ()
        self.bot.wait_after_search = Mock()
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.bot.check_reports = Mock()

        self.bot.cycle()

        self.assertEqual(driver.observations, [])
        self.assertEqual(self.bot.next_maintenance_check, order["eta_at"] + s.REPORT_RETURN_WINDOW)
        self.bot.check_reports.assert_not_called()
        self.assertEqual(self.journal()["marches"], [order])

    def test_training_overrun_preserves_two_current_returns_without_reopening_old_reports(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        s.write_json("plan.json", {**PLAN, "session_id": "training-return", "training": MAINTENANCE_PLAN["training"]})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        first = {**self.journal()["pending"], "eta_at": TIME + 80}
        second = {**first, "commander": "Balin", "coordinates": [121, 340], "attempted_at": TIME + 1, "eta_at": TIME + 82}
        self.bot.save_journal(None, [], marches=[first, second])
        self.now = first["eta_at"] - 1
        slot = ("training", "upper_left")
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: TRAINING_PROOF})
        driver.one_visit_per_cycle = True
        self.bot.maintenance_driver = driver
        self.bot.deferred_maintenance_at = Mock(return_value=None)  # Simulate a visit already in progress.

        def return_to_map(check_control):
            check_control()
            self.now += 25
            self.device.frame = "Isildur returning"
            self.bot.shot()
            return True

        driver.return_to_sweep = return_to_map
        self.reader.current_sweep_finished = lambda frame, order: frame == f"{order['commander']} returning"
        reads = []

        def check_report(order, **kwargs):
            reads.append(order["commander"])
            self.assertNotEqual(order["report_checked_at"], None)
            if order["commander"] == "Isildur":
                self.device.frame = "Balin returning"
                self.bot.shot()
            return True

        self.bot.check_reports = check_report
        self.bot.cycle()
        self.assertEqual(self.now, first["eta_at"] + 24)
        self.assertEqual(reads, ["Isildur"])
        self.assertEqual(driver.inputs, [slot])
        self.assertGreaterEqual(self.bot.report_watch_until(second), self.now)

        self.bot.cycle()
        self.assertEqual(reads, ["Isildur", "Balin"])
        self.assertEqual(driver.inputs, [slot])
        restarted = self.make_bot()
        restarted.check_reports = Mock(side_effect=AssertionError("duplicate report visit"))
        restarted.shot()
        self.assertFalse(restarted.check_observed_reports(restarted.journal["marches"], quick=True))
        restarted.check_reports.assert_not_called()

    def test_late_report_needs_a_current_exact_route_and_new_badge(self):
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 80}
        self.bot.save_journal(None, [], marches=[order])
        self.now = order["eta_at"] + 24
        self.device.frame = "map"
        self.bot.shot()
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.bot.check_reports = Mock()
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.bot.check_reports.assert_not_called()
        self.assertEqual(self.journal()["marches"], [order])

        self.now = order["eta_at"] + s.REPORT_RETURN_WINDOW + s.MAX_MAINTENANCE_VISIT + 1
        self.bot.shot()
        self.reader.current_sweep_finished.return_value = True
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.bot.check_reports.assert_not_called()

    def test_heal_once_can_verify_one_treatment_without_any_sweep(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, HEAL, HEAL_PROOF

        plan = {**PLAN, "session_id": "heal-only", "apothecary": {**MAINTENANCE_PLAN["apothecary"],
                "speedups": {"enabled": False}}}
        s.write_json("heal-plan.json", plan)
        self.bot.plan_path = s.P("heal-plan.json")
        slot = ("heal", None)
        driver = RoutingMaintenanceDriver(self, {slot: HEAL}, {slot: HEAL_PROOF})
        self.bot.maintenance_driver = driver
        self.bot.observer = Mock()
        self.bot.observer.status.return_value = {"gap": None}
        self.bot.try_send = Mock(side_effect=AssertionError("healing attempted a march"))

        self.assertEqual(self.bot.heal_once(), 0)
        self.assertEqual(driver.inputs, [slot])
        self.assertEqual(self.bot.state, "maintenance verified")
        self.assertIsNone(self.bot.maintenance.pending)
        self.bot.try_send.assert_not_called()
        self.assertEqual(self.device.taps, [])
        self.assertEqual(read_object(s.P("plan.json"), {}), PLAN)

    def test_unavailable_refill_levy_and_recall_do_not_block_barracks(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        plan = {**PLAN, "session_id": "mixed-support", "training": MAINTENANCE_PLAN["training"],
                "refill": MAINTENANCE_PLAN["refill"], "troops": {"auto_fill": True},
                "levy": {"enabled": True, "max_claims_per_session": 1},
                "recall_speedups": {"enabled": True, "min_remaining_seconds": 60, "max_item_seconds": 60,
                                    "keep_items": 3, "max_items_per_session": 1, "priorities": ["Return 1m"]}}
        s.write_json("plan.json", plan)
        slot = ("training", "upper_left")
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: TRAINING_PROOF})
        self.bot.maintenance_driver = driver
        self.bot.candidates = Mock(return_value=())

        self.bot.cycle()

        report = read_object(s.P("report.json"), {})
        self.assertEqual(driver.inputs, [slot], report.get("state"))
        self.assertEqual(report["maintenance"]["unsupported_kinds"], ["levy", "recall_speedup", "refill"])
        self.assertEqual(report["maintenance"]["training"]["units_submitted"], {"Militia": 4})
        actions = report["actions"]
        for kind in ("refill", "levy", "recall_speedup"):
            self.assertEqual(actions[kind]["state"], "Unavailable")
            self.assertTrue(actions[kind]["configured"])
            self.assertFalse(actions[kind]["supported"])
        self.assertEqual(actions["training"]["subjects"]["upper_left"], "maintenance verified")
        self.assertEqual(actions["heal"]["state"], "Disabled")
        self.assertEqual(actions["outfit"]["state"], "Disabled")
        self.assertNotEqual(actions["sweep"]["state"], "Blocked")
        self.bot.candidates.assert_called_once()

    def test_an_unavailable_named_refit_does_not_block_a_ready_army(self):
        plan = {
            **PLAN, "session_id": "isolated-refit",
            "sweep": [*PLAN["sweep"], {"commander": "Balin"}],
            "troops": {"auto_fill": True, "commanders": {"Balin": {"manual": {"Guardian": 100}}}},
        }
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.assertEqual(self.bot.check_row({**ROW, "name": "Balin"}, MOB)[1],
                         "configured troop composition needs a qualified refill adapter")
        self.assertEqual(self.commit(), "pending")
        self.assertEqual(self.device.taps, [s.SEND])

    def test_status_reports_loaded_adapter_and_effective_outfit_exclusions(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN

        plan = {**PLAN, "plan_id": "equip-qa", "session_id": "features",
                "selection": {"exclude": ["Balin"]},
                "outfit": [{"commander": "Balin", "units": {"Militia": 4}}],
                "apothecary": MAINTENANCE_PLAN["apothecary"]}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.report("fixture")
        actions = read_object(s.P("report.json"), {})["actions"]
        self.assertEqual(actions["outfit"]["subjects"], {"Balin": "Excluded by the effective plan"})
        self.assertEqual(actions["outfit"]["state"], "No queued job")
        for kind in ("heal", "owned_speedup"):
            self.assertEqual(actions[kind]["reason"], "No live maintenance adapter loaded for this run")
        self.assertEqual(actions["sweep"]["state"], "Awaiting observation")
        with contextlib.redirect_stdout(io.StringIO()) as console:
            self.assertEqual(s.show_status(), 0)
        self.assertIn("Apothecary | Unavailable | No live maintenance adapter loaded for this run",
                      console.getvalue())
        self.assertEqual(self.device.taps, [])

    def test_train_once_verifies_one_barracks_job_without_a_sweep(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        s.write_json("training-plan.json", {"session_id": "train-only", "training": MAINTENANCE_PLAN["training"]})
        self.bot.plan_path = s.P("training-plan.json")
        slot = ("training", "upper_left")
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: TRAINING_PROOF})
        self.bot.maintenance_driver = driver
        self.bot.observer = Mock()
        self.bot.observer.status.return_value = {"gap": None}
        self.bot.try_send = Mock(side_effect=AssertionError("training attempted a march"))

        self.assertEqual(self.bot.maintenance_once("training"), 0)
        self.assertEqual(self.bot.maintenance_once("training"), 3)
        self.assertEqual(driver.inputs, [slot])
        self.assertIsNone(self.bot.maintenance.pending)
        self.bot.try_send.assert_not_called()
        self.assertEqual(self.device.taps, [])
        self.assertEqual(read_object(s.P("plan.json"), {}), PLAN)

    def test_local_restart_reconciles_same_session_maintenance_after_eligible_search(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        plan = {**PLAN, "session_id": "local-restart", "training": MAINTENANCE_PLAN["training"]}
        s.write_json("plan.json", plan)
        slot = ("training", "upper_left")
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: None})
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: ()
        self.bot.wait_after_search = Mock()
        self.bot.cycle()
        pending = self.bot.maintenance.pending
        self.assertIsNotNone(pending)
        self.assertEqual(driver.inputs, [slot])
        status = read_object(s.P("report.json"), {})["actions"]["training"]
        self.assertEqual(status["state"], "Pending verification")
        self.assertEqual(status["subjects"], {"upper_left": "Unresolved"})

        restarted = self.make_bot()
        restarted.maintenance_driver = driver
        restarted.open_local_search = Mock(side_effect=AssertionError("already verified home"))
        restarted.wait_after_search = Mock()
        def candidates(_):
            self.assertEqual(restarted.maintenance.pending, pending)
            return ()

        restarted.candidates = candidates
        self.assertEqual(restarted.maintenance.pending, pending)
        driver.previews[slot] = TRAINING_PROOF
        self.now = pending["receipt_retry_at"]

        def resume():
            restarted.cycle()
            return 0

        restarted.run_continuous = resume
        self.assertEqual(restarted.run_local("owner", FIXTURE_HOME), 0)
        self.assertIsNone(restarted.maintenance.pending)
        self.assertEqual(driver.inputs, [slot])
        restarted.open_local_search.assert_not_called()

    def test_independent_training_and_healing_timers_resume_while_march_slot_is_full(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF, HEAL, HEAL_PROOF

        training = {**MAINTENANCE_PLAN["training"], "queues": ["upper_left", "upper_right"],
                    "max_units": 12, "max_spend": {"grain": 36}}
        plan = {**PLAN, "session_id": "timers", "training": training,
                "apothecary": {**MAINTENANCE_PLAN["apothecary"], "speedups": {"enabled": False}}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        start = self.now
        march = {**self.journal()["pending"], "eta_at": start + 200}
        self.bot.save_journal(None, [], marches=[march])
        busy = {"job": {"id": "upper_left", "state": "busy", "job_id": "already-training", "remaining_seconds": 90}}
        free_2 = {**TRAINING, "job": {"id": "upper_right", "state": "free", "job_id": "prior-2"}}
        proof_2 = {"job": {**TRAINING_PROOF["job"], "id": "upper_right", "remaining_seconds": 30}}
        heal_proof = {"job": {**HEAL_PROOF["job"], "remaining_seconds": 45}}
        first, second, healing = ("training", "upper_left"), ("training", "upper_right"), ("heal", None)
        driver = RoutingMaintenanceDriver(self, {first: busy, second: free_2, healing: HEAL}, {second: proof_2, healing: heal_proof})
        self.bot.maintenance_driver = driver
        self.bot.cycle()
        self.assertEqual(driver.inputs, [second])
        self.assertEqual(driver.observations, [first, second, second])
        self.assertEqual(self.bot.next_maintenance_check, 0)
        self.now += 5
        restarted = self.make_bot()
        restarted.maintenance_driver = driver
        restarted.cycle()
        self.assertEqual(driver.inputs, [second, healing])
        self.assertEqual(driver.observations[-2:], [healing, healing])
        schedule = restarted.maintenance.schedule("timers", restarted.revision)["entries"]
        self.assertEqual(schedule["training"]["upper_left"]["at"], start + 90)
        self.assertEqual(schedule["training"]["upper_right"]["at"], start + 30)
        self.assertEqual(schedule["heal"][""]["at"], start + 50)
        self.now = start + 30
        driver.previews[second] = {"job": {**proof_2["job"], "remaining_seconds": 5}}
        restarted.cycle()
        self.assertEqual(driver.inputs, [second, healing])
        self.assertEqual(restarted.next_maintenance_check, start + 35)
        self.now += 5
        driver.previews[second] = {**free_2, "job": {**free_2["job"], "job_id": "next"}}
        driver.proofs[second] = {"job": {**proof_2["job"], "job_id": "next-2"}}
        restarted.cycle()
        self.assertEqual(driver.inputs, [second, healing, second])
        self.assertEqual(restarted.maintenance.totals("timers")["trained"], {"Militia": 8})
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertTrue(restarted.state.startswith("waiting for confirmed marches; next completion observation in "))
        with contextlib.redirect_stdout(io.StringIO()) as output, patch.object(s.time, "time", return_value=self.now):
            self.assertEqual(s.show_status(), 0)
        actions = read_object(s.P("report.json"), {})["actions"]
        self.assertEqual(actions["sweep"]["state"], "Waiting")
        self.assertEqual(actions["training"]["state"], "Waiting")
        self.assertEqual(actions["training"]["subjects"]["upper_left"], "verified job active")
        self.assertIn("Barracks | Waiting | Scheduled after the last observed check", output.getvalue())
        self.assertIn("Maintenance training (upper_left): verified job active | next check in 55s", output.getvalue())

    def test_maintenance_view_must_restore_safe_sweep_boundary(self):
        from test_maintenance_flow import PLAN as MAINTENANCE_PLAN, TRAINING, TRAINING_PROOF

        s.write_json("plan.json", {**PLAN, "session_id": "test", "training": MAINTENANCE_PLAN["training"]})
        slot = "training", "upper_left"
        driver = RoutingMaintenanceDriver(self, {slot: TRAINING}, {slot: TRAINING_PROOF})
        driver.restore = False
        self.bot.maintenance_driver = driver
        self.bot.candidates = lambda _: ()
        self.bot.recover_stalled_workflow = Mock(return_value=False)
        self.assertEqual(self.bot.run_continuous(), 1)
        self.bot.recover_stalled_workflow.assert_called_once()
        self.assertEqual(driver.inputs, [slot])
        self.assertIn("no safe map or Search control verified", self.bot.state)
        self.assertEqual(self.device.taps, [])

    def test_sweeping_resumes_after_a_delayed_maintenance_exit_without_repeating_back(self):
        from navigation import NavigationView

        back = (0.04, 0.04)
        views = {
            "army": NavigationView("army", "back", back),
            "fading": NavigationView("army", "back"),
            "city": NavigationView("settlement", "back", back),
            "map": NavigationView("map"),
        }
        self.reader.navigation_view = lambda frame, scene: views[frame]
        self.reader.recovery_header = lambda frame: np.zeros((24, 96), dtype=np.uint8)
        self.device.frame = "map"

        def capture():
            if self.device.frame == "fading":
                self.now += 4
            return self.device.frame

        def tap(*point):
            self.assertEqual(point, back)
            self.device.taps.append(point)
            self.device.frame = {"army": "fading", "city": "map"}[self.device.frame]

        def sleep(seconds):
            self.now += seconds
            if self.bot.state.startswith("waiting for a verified navigation result"):
                self.device.frame = "city"

        def interrupted_maintenance():
            self.device.frame = "army"
            self.bot.shot()
            raise s.WorkflowRecheck("maintenance visit interrupted")

        def next_sweep(_rules):
            if self.device.taps:
                self.assertEqual(self.device.frame, "map")
                self.bot.finished_once = True
            return ()

        self.device.shot = capture
        self.device.tap = tap
        self.bot._sleep = sleep
        self.bot.candidates = Mock(side_effect=next_sweep)
        self.bot.idle_maintenance = Mock(side_effect=interrupted_maintenance)
        self.bot.scheduled_work_due = Mock(side_effect=lambda: self.bot.finished_once)
        self.assertEqual(self.bot.run_continuous(), 0)
        self.bot.idle_maintenance.assert_called_once()
        self.assertEqual(self.bot.candidates.call_count, 2)
        self.assertEqual(self.device.taps, [back, back])
        self.assertIsNone(self.bot.navigation_edge)

    def test_lost_adb_response_and_restart_block_a_second_send(self):
        self.device.failure = TimeoutError("response lost")
        with self.assertRaises(TimeoutError):
            self.commit()
        self.bot = self.make_bot()
        self.assertEqual(self.commit(), "pending")
        self.assertEqual(self.device.taps, [s.SEND])
        self.assertIsNotNone(self.journal()["pending"])

    def test_receipt_survives_restart_and_duplicate_report_is_rejected(self):
        self.commit()
        restarted = self.make_bot(once=True)
        self.now += 100
        pending = self.journal()["pending"]
        self.assertTrue(restarted.check_reports())
        journal = self.journal()
        self.assertIsNone(journal["pending"])
        self.assertEqual(journal["receipts"][0]["result"], "victory")
        self.assertTrue(restarted.finished_once)
        later = self.make_bot()
        self.assertFalse(later.matches_report(pending, self.reader.battle_detail("reports")))
        self.assertFalse(later.check_reports())
        self.assertEqual(self.device.taps, [s.SEND])

    def test_unrelated_report_remains_unverified(self):
        self.commit()
        self.now += 100
        self.reader.battle_detail = lambda frame: {
            "commander": "Isildur", "coordinates": [119, 340], "level": 40, "reported_at": TIME + 82}
        self.assertFalse(self.bot.check_reports())
        self.assertEqual(self.journal()["receipts"], [])

    def test_old_report_cannot_confirm_current_dispatch(self):
        self.commit()
        self.now += 100
        self.reader.battle_detail = lambda frame: {
            "commander": "Isildur", "coordinates": [120, 340], "level": 40, "reported_at": TIME - 1}
        self.assertFalse(self.bot.check_reports())

    def test_defeat_and_draw_are_matched_to_the_dispatch(self):
        for game_label, expected in (("Failure", "defeat"), ("Draw", "draw")):
            with self.subTest(label=game_label):
                self.device.frame = "armies"
                self.reader.outcome = game_label
                start = self.now
                self.reader.battle_detail = lambda frame: {
                    "commander": "Isildur", "coordinates": [120, 340], "level": 40, "reported_at": start + 82}
                self.assertEqual(self.commit(), "pending")
                self.now += 100
                self.assertTrue(self.bot.check_reports())
                self.assertEqual(self.journal()["receipts"][-1]["result"], expected)

    def test_wrong_screen_target_commander_and_unreadable_order_cannot_send(self):
        cases = [
            ("map", self.reader.target, ROW, self.reader.order_data),
            ("armies", (39, [120, 340]), ROW, self.reader.order_data),
            ("armies", (40, [121, 340]), ROW, self.reader.order_data),
            ("armies", self.reader.target, {**ROW, "name": "Balin"}, self.reader.order_data),
            ("armies", self.reader.target, {**ROW, "power": None}, self.reader.order_data),
            ("armies", self.reader.target, {**ROW, "stamina": None}, self.reader.order_data),
            ("armies", self.reader.target, ROW, (True, None, 20)),
            ("armies", self.reader.target, ROW, (True, 279, None)),
            ("armies", self.reader.target, ROW, (True, 279, 151)),
            ("armies", self.reader.target, ROW, (True, 301, 20)),
        ]
        for frame, target, row, order in cases:
            with self.subTest(frame=frame, target=target, row=row, order=order):
                self.device.frame = frame
                self.reader.target, self.reader.row, self.reader.order_data = target, row, order
                self.assertEqual(self.commit(), "error")
                self.assertEqual(self.journal(), {})
                self.assertEqual(self.device.taps, [])

    def test_cancel_while_writing_intent_never_calls_android(self):
        original = self.bot.save_journal

        def pause_after_save(pending, receipts, sessions=None, marches=None):
            original(pending, receipts, sessions, marches)
            if pending:
                s.write_json("plan.json", {**PLAN, "paused": True})

        self.bot.save_journal = pause_after_save
        with self.assertRaises(ControlChanged):
            self.commit()
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.device.taps, [])

    def test_dispatch_journal_write_failure_keeps_game_untouched(self):
        with patch.object(self.bot, "save_journal", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.commit()
        self.assertEqual(self.device.taps, [])

    def test_same_plan_id_edit_is_detected(self):
        s.write_json("plan.json", {**PLAN, "sweep": [{"commander": "Balin"}]})
        with self.assertRaises(ControlChanged):
            self.commit()
        self.assertEqual(self.device.taps, [])

    def test_paused_and_malformed_plans_beat_scan_commands_and_outfit(self):
        s.write_json("commands.json", {"id": "blocked", "actions": [{"tap": [50, 50]}]})
        self.bot.commands = True
        self.bot.scan = lambda: self.fail("scan ran")
        self.bot.do_outfits = lambda: self.fail("outfit ran")
        self.bot.run_commands = lambda todo: self.fail("commands ran")
        s.write_json("plan.json", {**PLAN, "paused": True, "scan": True})
        self.bot.cycle()
        Path(s.P("plan.json")).write_text("{", encoding="utf-8")
        self.bot.cycle()
        self.assertEqual(self.bot.rules(), [])
        self.assertIsNotNone(self.bot.plan_error)
        self.assertEqual(self.device.taps, [])

    def test_plan_schema_rejects_malformed_bounds(self):
        invalid = [
            {**PLAN, "paused": "false"},
            {**PLAN, "outfit": [{"commander": "Isildur", "units": {"Unit": -1}}]},
            {**PLAN, "sweep": [{"commander": "Isildur", "max_level": 1, "min_level": 20}]},
            {**PLAN, "sweep": [{"commander": "Isildur", "min_stamina": True}]},
        ]
        for plan in invalid:
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                validate_plan(plan)

    def test_dry_run_uses_cli_without_connecting_and_rejects_bad_plan(self):
        with patch.object(s, "Device", side_effect=AssertionError("connected")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(s.main(["--dry-run"]), 0)
            Path(s.P("plan.json")).write_text("[]", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(s.main(["--dry-run"]), 1)

    def test_dry_run_validates_the_exact_local_launch_plan_without_an_observer_or_emulator(self):
        requested = {**PLAN, "plan_id": "live-plan-check", "local_search_radius": 40}
        s.write_json("launch.json", requested)
        output = io.StringIO()
        build = io.StringIO()
        with (patch.object(s, "Device", side_effect=AssertionError("connected")),
              patch.object(s, "verify_startup_source", return_value={"git_revision": "fixture"}),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(build)):
            self.assertEqual(s.main(["--dry-run", "--plan-file", s.P("launch.json"),
                                     "--local-home", "Home", "315", "480"]), 0)
        printed = json.loads(output.getvalue())
        self.assertEqual(printed, requested)
        self.assertIn(f"effective plan {s.plan_revision(printed)}", build.getvalue())

    def test_dry_run_reads_an_explicit_draft_config_through_the_shared_validator(self):
        s.write_json("config.json", {"adb_server_port": 0})
        draft = {"ocr_threads": 8}
        s.write_json("draft-config.json", draft)
        build = io.StringIO()
        with (patch.object(s, "Device", side_effect=AssertionError("connected")),
              patch.object(s, "verify_startup_source", return_value={"git_revision": "fixture"}),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(build)):
            self.assertEqual(s.main(["--dry-run", "--config-file", s.P("draft-config.json")]), 0)
        self.assertIn(f"config {s.plan_revision({**s.CONFIG, **draft})}", build.getvalue())
        self.assertEqual(s.read_object(s.P("config.json"), {}), {"adb_server_port": 0})

    def test_dry_run_refuses_missing_explicit_settings_files(self):
        with (patch.object(s, "Device", side_effect=AssertionError("connected")),
              patch.object(s, "verify_startup_source", return_value={"git_revision": "fixture"}),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            for flag in ("--plan-file", "--config-file"):
                with self.subTest(flag=flag):
                    self.assertEqual(s.main(["--dry-run", flag, s.P("missing.json")]), 1)

    def test_status_reports_fort_adapter_and_ignores_a_catalog_from_another_plan(self):
        s.write_json("report.json", {
            "state": "looking for a mob", "effective_plan_revision": "active-plan",
            "forts": {"enabled": True, "transfer_adapter": "unavailable",
                      "catalog": {"revision": "old-plan", "state": "land overview verified"}},
        })
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(s.show_status(), 0)
        self.assertIn("Fort staging | Unavailable | Commander transfers are unavailable in this runner",
                      output.getvalue())
        self.assertNotIn("land overview verified", output.getvalue())

    def test_overnight_trace_links_exact_pending_order_to_send_input(self):
        self.bot.input_trace_file = s.P("fixture-inputs.jsonl")
        self.assertEqual(self.commit(), "pending")
        event = json.loads(Path(self.bot.input_trace_file).read_text(encoding="utf-8"))
        self.assertEqual(event["result"], "sent")
        self.assertEqual(event["dispatch_order"], self.journal()["pending"])
        self.assertTrue(event["input_id"])

    def test_headless_status_reads_the_overnight_publication_with_console_separators(self):
        report = s.P("overnight-summary.json")
        s.atomic_json(report, {"window": {"start": 1798885620, "as_of": 1798885680},
                               "totals": {"verified_battles": 6, "peak_observed_outbound": 4,
                                          "rewards": {"mathom_coins": {"known_total": None, "unknown": 6},
                                                      "gems": {"known_total": 90, "unknown": 5}}}})
        with patch.dict("os.environ", {"RTA_OVERNIGHT_REPORT": report}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(s.show_status(), 0)
        self.assertIn(" | 6 verified battles", out.getvalue())
        self.assertIn("Gems | 90 verified | 5 unreadable", out.getvalue())

    def test_once_exits_after_one_verified_battle(self):
        self.replay_once()

    def replay_once(self):
        bot = self.make_bot(once=True)
        self.device.frame = "map"
        bot.find = lambda _: iter([MOB, MOB])
        bot._sleep = lambda seconds: setattr(self, "now", self.now + seconds)
        self.reader.current_sweep_finished = lambda frame, order: self.now >= order["attempted_at"] + 82
        self.reader.battle_detail = lambda frame: {
            "commander": "Isildur", "coordinates": [120, 340], "level": 40, "reported_at": TIME + 82}
        self.assertEqual(bot.run(), 0)
        self.assertEqual(self.device.taps.count(s.SEND), 1)
        self.assertTrue(bot.finished_once)
        self.assertEqual(self.journal()["receipts"][0]["result"], "victory")
        return bot

    def test_named_difficulty_override_blocks_final_dispatch(self):
        rule = {**PLAN["sweep"][0], "allowed_difficulties": []}
        s.write_json("plan.json", {**PLAN, "sweep": [rule]})
        self.bot.reload()
        self.assertEqual(self.commit(), "skip")
        self.assertEqual(self.device.taps, [])

    def test_exact_named_level_rejects_a_lower_native_search_result(self):
        rule = {**PLAN["sweep"][0], "min_level": MOB[0] + 1, "max_level": MOB[0] + 1,
                "allowed_difficulties": ["Evenly matched"]}
        s.write_json("plan.json", {**PLAN, "sweep": [rule]})
        self.bot.reload()
        self.assertEqual(self.commit(), "error")
        self.assertEqual(self.device.taps, [])

    def test_unknown_confirmation_difficulty_blocks_dispatch(self):
        self.reader.encounter_difficulty = lambda frame: None
        self.assertEqual(self.commit(), "skip")
        self.assertEqual(self.device.taps, [])

    def test_mob_restrictions_preserve_exact_king_and_exclusion_priority(self):
        king = "Aragorn II, King of Men"
        plan = {**PLAN, "sweep": [*PLAN["sweep"], {"commander": king,
                                                  "mob_include": ["Mumakil", "Fell Beast"],
                                                  "mob_exclude": ["Fell Beast"]}],
                "safety": {"target_commanders": {"Mumakil": {"commanders": [king]},
                                                 "Oliphaunt": {"commanders": [king]}}}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        command = s.target_commander_allowed
        self.assertFalse(command(plan, "Mûmakil Fort 2", "Isildur"))
        self.assertFalse(command(plan, "Giant Oliphaunt", "Aragorn"))
        self.assertTrue(command(plan, "Mûmakil Fort 2", king))
        self.assertFalse(command(plan, "Fell Beast", king))
        self.assertTrue(command(plan, "Fell Beast", "Isildur"))

    def test_idle_watchdog_refreshes_the_workflow_at_ten_seconds_without_a_tap(self):
        self.device.frame = "map"
        self.bot.nap = Mock()
        self.bot.observe_march_rail_due = Mock()
        self.bot.nap_until_work(60)
        self.bot.nap.assert_called_once_with(10)
        self.now += 9
        self.bot.refresh_stalled_workflow()
        self.assertEqual(self.bot.capture_count, 0)
        self.now += 1
        self.bot.refresh_stalled_workflow()
        self.assertEqual(self.bot.capture_count, 1)
        self.bot.observe_march_rail_due.assert_called_once()
        self.assertEqual(self.device.taps, [])
        self.bot.refresh_stalled_workflow()
        self.assertEqual(self.bot.capture_count, 1)

    def test_idle_watchdog_schedules_from_start_even_with_native_capture_latency(self):
        self.device.frame = "map"
        self.bot.observe_event = Mock()

        def capture():
            self.now += 1.286
            return self.device.frame

        self.device.shot = capture
        for elapsed in (10, 20, 30):
            self.now = TIME + elapsed
            self.assertTrue(self.bot.refresh_stalled_workflow())
            self.assertEqual(self.bot.workflow_check_at(), TIME + elapsed + 10)
        starts = [call.kwargs["at"] for call in self.bot.observe_event.call_args_list
                  if call.args == ("workflow_check_started",)]
        self.assertEqual(starts, [TIME + 10, TIME + 20, TIME + 30])
        self.assertEqual(self.device.taps, [])

    def test_nested_idle_recovers_by_advancing_native_search_before_resuming_work(self):
        start = (40, FIXTURE_HOME, 1, 3)
        next_result = (40, FIXTURE_HOME, 2, 3)
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.device.frame = start
        self.bot.run_context = {"mode": "continuous"}
        self.bot.observe_march_rail_due = Mock()
        original_tap = self.device.tap

        def tap(*point):
            original_tap(*point)
            if point == s.GO:
                self.device.frame = next_result

        self.device.tap = tap

        def blocked_cycle():
            with self.bot.watch_screen("search result focus", 18):
                self.now += 10
                self.bot.wait_for(lambda frame: False)

        def resumed_cycle():
            self.assertEqual(self.bot.workflow_search_result, next_result)
            self.bot.finished_once = True

        calls = iter((blocked_cycle, resumed_cycle))
        self.bot.cycle = lambda: next(calls)()
        self.assertEqual(self.bot.run_continuous(), 0)
        self.assertEqual(self.device.taps, [s.GO])
        self.bot.observe_march_rail_due.assert_called_once()

    def test_ineffective_inputs_do_not_extend_a_stalled_workflow(self):
        self.device.frame = "map"
        self.bot.run_context = {"mode": "continuous"}
        self.bot.observe_march_rail_due = Mock()
        with self.assertRaises(s.WorkflowRecheck):
            with self.bot.watch_screen("native list", 30):
                self.bot.mark_workflow_progress(("scene", "map"))
                for _ in range(5):
                    self.now += 2
                    self.bot.tap(s.BACK)
                    self.bot.mark_workflow_progress(("scene", "map"))
                self.bot.wait_for(lambda frame: False)
        self.assertEqual(self.device.taps, [s.BACK] * 4)

    def test_verified_independent_recovery_updates_the_callers_workflow_progress(self):
        self.device.frame = "map"
        self.bot.run_context = {"mode": "continuous"}
        self.bot.shot()
        with self.bot.watch_screen("local Mobs startup", 16):
            self.now += 3
            with self.bot.watch_screen("recover native map", 10, independent=True):
                self.bot.tap(s.BACK)
                self.now += 4
                self.bot.tap(s.BACK)
                self.now += 4
                image = self.bot.shot()
                self.bot.observe_scene(image, "map")
            self.bot.tap(s.SEARCH, verified_frame=image)
        self.assertEqual(self.device.taps, [s.BACK, s.BACK, s.SEARCH])

    def test_nested_screen_budget_does_not_hide_an_earlier_parent_deadline(self):
        with self.bot.watch_screen("maintenance", 6):
            self.now += 5
            with self.bot.watch_screen("training selector", 20):
                self.now += 1
                with self.assertRaisesRegex(s.ScreenStalled, "maintenance exceeded"):
                    self.bot.shot()
        self.assertEqual(self.bot.capture_count, 0)

    def test_bound_native_capture_uses_remaining_parent_time_and_cannot_return_a_stale_frame(self):
        def wait_for_transport(seconds):
            self.now += seconds
            raise subprocess.TimeoutExpired("screencap", seconds)

        self.device.capture_within = Mock(side_effect=wait_for_transport)
        self.device.shot = Mock(side_effect=AssertionError("unbounded native capture"))
        with self.bot.watch_screen("maintenance", 8):
            self.now += 7.75
            with self.bot.watch_screen("training selector", 12):
                with self.assertRaisesRegex(s.ScreenStalled, "maintenance exceeded"):
                    self.bot.shot()
        self.device.capture_within.assert_called_once_with(.25)
        self.assertEqual(self.bot.capture_count, 0)
        self.assertFalse(self.bot.frame_current)
        self.assertEqual(self.device.taps, [])

    def test_pending_receipt_keeps_the_watchdog_from_abandoning_reconciliation(self):
        self.bot.run_context = {"mode": "continuous"}
        self.bot.journal["pending"] = {"commander": "Isildur"}
        with self.bot.watch_screen("confirming dispatch", 25):
            self.now += 10
            self.assertEqual(self.bot.wait_for(lambda frame: frame == "armies"), "armies")
            self.bot.journal["pending"] = None
            with self.assertRaises(s.WorkflowRecheck):
                self.bot.shot()
        self.assertEqual(self.bot.capture_count, 1)

    def test_native_capture_timeout_before_screen_deadline_uses_screen_recovery(self):
        self.device.capture_within = Mock(side_effect=subprocess.TimeoutExpired("screencap", 20))
        with self.bot.watch_screen("maintenance", 30):
            with self.assertRaisesRegex(s.ScreenStalled, "maintenance screenshot transport timed out"):
                self.bot.shot()

        self.assertEqual(self.bot.capture_count, 0)
        self.assertFalse(self.bot.frame_current)
        self.assertEqual(self.device.taps, [])

    def test_shared_recognition_stops_before_a_second_crop_when_the_plan_pauses(self):
        reader = s.Reader.__new__(s.Reader)
        reader.frame, reader.crops, reader.previous_crops = None, {}, OrderedDict()
        reader.ocr_calls = reader.ocr_seconds = reader.ocr_cache_hits = 0
        self.bot.r = reader
        image = np.zeros((540, 960, 3), np.uint8)

        def pause_after_crop(*args, **kwargs):
            self.now += .1
            s.write_json("plan.json", {**PLAN, "paused": True})
            return SimpleNamespace(txts=["Notification"], scores=[1])

        reader.ocr = Mock(side_effect=pause_after_crop)

        def workflow():
            return (reader.read_fixed_line(image, (110, 26, 365, 82)),
                    reader.read_fixed_line(image, (365, 26, 500, 82)))

        with self.assertRaisesRegex(ControlChanged, "Plan paused or changed"):
            self.bot.run(workflow)
        reader.ocr.assert_called_once()
        self.assertEqual(self.device.taps, [])
        self.assertEqual(reader.crops, {})

    def test_workflow_recheck_does_not_tap_search_with_fresh_completion_due(self):
        self.device.frame = (40, FIXTURE_HOME, 1, 3)
        self.reader.panel = lambda frame: frame
        self.reader.screen = lambda frame: "search"
        self.bot.scheduled_work_due = Mock(return_value=True)
        self.bot.shot()
        self.assertTrue(self.bot.recover_stalled_workflow())
        self.assertEqual(self.device.taps, [])

    def test_session_stamina_and_commander_caps_survive_restart(self):
        plan = {**PLAN, "session_id": "caps", "caps": {"max_stamina": 20},
                "selection": {"include": ["Isildur"], "max_total_commanders": 1}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.start_session()
        self.assertEqual(self.commit(), "pending")
        self.now += 100
        restarted = self.make_bot()
        self.assertTrue(restarted.check_reports())
        self.assertEqual(restarted.session()["reserved_stamina"], 20)
        self.assertEqual(restarted.session()["attempted_commanders"], ["isildur"])
        self.assertEqual(restarted.session()["totals"]["rewards"]["gems"]["known_total"], 72)
        restarted.cycle()
        self.assertEqual(restarted.state, "session stamina cap")
        self.assertEqual(self.device.taps, [s.SEND])

    def test_session_cap_keeps_verified_march_open_until_the_report_is_due(self):
        plan = {**PLAN, "session_id": "caps", "caps": {"max_stamina": 20},
                "selection": {"include": ["Isildur"], "max_concurrent": 2}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.start_session()
        self.assertEqual(self.commit(), "pending")
        self.reader.observed_sweeping_marches = lambda frame: [
            {"commander": "Isildur", "coordinates": [120, 340], "remaining_seconds": 82}]
        self.bot.reconcile_dispatch(self.journal()["pending"])
        self.bot.nap_until_work = lambda seconds: None
        self.bot.cycle()
        self.assertFalse(self.bot.finished_once)
        self.assertTrue(self.bot.state.startswith("session stamina cap; next completion observation"))
        self.now += 82
        self.assertTrue(self.bot.check_reports(self.bot.journal["marches"][0]))
        self.bot.cycle()
        self.assertEqual(self.bot.state, "session stamina cap")
        self.assertEqual(self.device.taps, [s.SEND])

    def test_proven_march_releases_other_slots_but_not_same_commander_or_target(self):
        s.write_json("plan.json", {**PLAN, "selection": {"max_concurrent": 2},
                                  "sweep": [*PLAN["sweep"], {"commander": "Balin"}]})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        self.reader.observed_sweeping_marches = lambda frame: [
            {"commander": "Isildur", "coordinates": [120, 340], "remaining_seconds": 82},
        ]
        self.reader.report_badge = Mock(return_value=10)
        self.bot.reconcile_dispatch(self.journal()["pending"])
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(len(self.journal()["marches"]), 1)
        self.assertEqual(self.journal()["marches"][0]["report_badge_before"], 10)
        self.device.frame = "armies"
        self.assertEqual(self.commit(), "error")
        self.reader.target = (40, [121, 340])
        self.reader.row = {**ROW, "name": "Balin"}
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), (40, (121, 340), "Marshal"), "Balin", 279), "pending")
        restarted = self.make_bot()
        self.assertEqual(len(restarted.journal["marches"]), 1)
        self.assertEqual(restarted.journal["pending"]["commander"], "Balin")
        self.assertEqual(self.device.taps, [s.SEND, s.SEND])

    def test_unconfirmed_dispatch_preserves_reservations_and_does_not_block_a_distinct_send(self):
        s.write_json("plan.json", {**PLAN, "session_id": "run", "selection": {"max_concurrent": 2},
                                  "sweep": [*PLAN["sweep"], {"commander": "Balin"}]})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.device.frame = "map"
        self.bot.shot()
        self.assertTrue(self.bot.isolate_unconfirmed_dispatch(pending))
        self.bot = self.make_bot()
        self.assertIsNone(self.bot.journal["pending"])
        self.assertTrue(self.bot.search_target_blocked(MOB[1]))
        self.assertEqual(s.outbound_marches(self.bot.journal["marches"], self.now), [])
        self.assertEqual(self.bot.journal["marches"][0]["commander"], "Isildur")
        self.assertEqual(self.bot.session()["reserved_stamina"], pending["cost"])

        self.device.frame = "armies"
        self.assertEqual(self.commit(), "error")
        self.reader.target = (40, [121, 340])
        self.reader.row = {**ROW, "name": "Balin"}
        self.assertEqual(self.bot.commit_dispatch(self.bot.shot(), (40, (121, 340), "Marshal"), "Balin", 279), "pending")
        self.assertEqual(self.journal()["pending"]["commander"], "Balin")
        self.assertEqual(self.device.taps, [s.SEND, s.SEND])

    def test_fresh_ready_army_requalifies_only_its_expired_prior_session_order(self):
        s.write_json("plan.json", {**PLAN, "session_id": "new",
                                  "sweep": [{**PLAN["sweep"][0], "min_troops": 6000}]})
        self.bot.reload()
        self.bot.local_home = FIXTURE_HOME
        old = {"binding": self.bot.binding, "session_id": "old", "commander": "Isildur",
               "coordinates": [119, 340], "home": list(FIXTURE_HOME), "cost": 10,
               "attempted_at": TIME - 450, "eta_at": TIME - 300, "march_seconds": 269}
        self.bot.save_journal(None, [], {"old": {"binding": self.bot.binding, "reserved_stamina": 10}}, [old])
        self.assertTrue(self.bot.can_inspect_sweeps())
        self.reader.row = {**ROW, "troop_count": None}
        self.assertEqual(self.commit(), "error")
        self.reader.row = {**ROW, "troop_count": 6294}
        self.now -= 2
        self.assertFalse(self.bot.can_inspect_sweeps())
        self.assertEqual(self.commit(), "pending")
        self.assertEqual(self.device.taps, [])
        self.assertEqual(self.journal()["marches"], [old])
        self.now += 2

        self.assertEqual(self.commit(), "pending")

        self.assertEqual(self.device.taps, [s.SEND])
        data = self.journal()
        self.assertEqual(data["pending"]["session_id"], "new")
        self.assertEqual(data["marches"], [])
        self.assertEqual(data["receipts"], [])
        saved, = data["sessions"]["old"]["unverified_battles"]
        self.assertEqual(saved, {**old, "outcome": None, "losses": None, "requalified_at": TIME})
        self.assertEqual(data["sessions"]["old"]["reserved_stamina"], 10)

    def test_expired_pending_dispatch_requires_matching_in_town_evidence_and_keeps_reservation(self):
        s.write_json("plan.json", {**PLAN, "session_id": "original"})
        self.bot.reload()
        pending = {"binding": self.bot.binding, "session_id": "original", "commander": "Isildur",
                   "coordinates": list(MOB[1]), "home": list(FIXTURE_HOME), "cost": 20,
                   "attempted_at": TIME - 600, "march_seconds": 279}
        self.bot.save_journal(pending, [], {"original": {"binding": self.bot.binding, "reserved_stamina": 20}})
        self.bot.observer = Mock()
        self.bot.observer.status.return_value = {"gap": None}
        self.bot.go_anchor = Mock(return_value=True)
        self.bot.report = Mock()
        self.bot.last_frame_at = TIME
        driver = self.bot.maintenance_driver = Mock(opened="Outfit")
        driver.inspect_in_town_army.return_value = {"panel": "outfit_reserves", "commander": "Balin"}

        self.now = TIME - 20
        self.assertEqual(self.bot.recover_expired_dispatch("Home", FIXTURE_HOME), 1)
        self.bot.go_anchor.assert_not_called()
        self.now = TIME
        self.assertEqual(self.bot.recover_expired_dispatch("Home", FIXTURE_HOME), 1)
        driver.return_to_sweep.assert_not_called()
        self.assertEqual(self.journal()["pending"], pending)
        driver.inspect_in_town_army.return_value["commander"] = "Isildur"
        driver.return_to_sweep.return_value = False
        self.assertEqual(self.bot.recover_expired_dispatch("Home", FIXTURE_HOME), 1)
        self.assertEqual(self.journal()["pending"], pending)

        driver.return_to_sweep.return_value = True
        self.assertEqual(self.bot.recover_expired_dispatch("Home", FIXTURE_HOME), 0)
        journal = self.journal()
        self.assertIsNone(journal["pending"])
        self.assertEqual(journal["receipts"], [])
        session = journal["sessions"]["original"]
        self.assertEqual(session["reserved_stamina"], 20)
        self.assertEqual(session["unverified_battles"], [{**pending, "outcome": None, "losses": None,
                                                         "dispatch_unverified": True, "own_outfit_observed_at": TIME}])
        self.bot.observer = None
        self.assertTrue(self.bot.search_target_blocked(MOB[1]))
        self.assertEqual(self.commit(), "skip")
        self.assertEqual(self.device.taps, [])

    def test_expired_current_order_keeps_the_stamina_reservation_when_requalified(self):
        plan = {**PLAN, "session_id": "current", "caps": {"max_stamina": 30}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.local_home = FIXTURE_HOME
        old = {"binding": self.bot.binding, "session_id": "current", "commander": "Isildur",
               "coordinates": [119, 340], "home": list(FIXTURE_HOME), "cost": 10,
               "attempted_at": TIME - 450, "eta_at": TIME - 300, "march_seconds": 269}
        sessions = {"current": {"binding": self.bot.binding, "reserved_stamina": 10}}
        self.bot.save_journal(None, [], sessions, [old])
        self.reader.row = {**ROW, "troop_count": 6294}
        for guards in ({"safety": {"max_session_losses": 200}},
                       {"caps": {"stop_on_outcomes": ["defeat"]}}):
            self.bot.plan = {**plan, **guards}
            self.assertIsNone(self.bot.requalifiable_order("Isildur"))
        self.bot.plan = plan
        self.assertEqual(self.commit(), "pending")
        journal = self.journal()
        self.assertFalse(journal["marches"])
        self.assertFalse(journal["receipts"])
        self.assertEqual(journal["sessions"]["current"]["reserved_stamina"], 30)
        self.assertIsNone(journal["sessions"]["current"]["unverified_battles"][0]["outcome"])
        self.assertEqual(self.bot.cap_reason(), "session stamina cap")

    def test_native_low_unit_warning_routes_to_refill_before_an_unrestricted_send(self):
        plan = {**PLAN, "session_id": "current",
                "selection": {"include": ["Isildur"]},
                "safety": {"difficulty_mode": "Unrestricted"}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.maintenance_driver = Mock(kinds={"refill"}, native_refill=True)
        self.reader.row = {**ROW, "troop_count": 784}
        self.reader.order_low_units = Mock(return_value=True)

        self.assertEqual(self.commit(), "maintenance")
        self.assertEqual(self.device.taps, [])
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.bot.session()["refill_reservations"], ["isildur"])

        # The same observed troops can be sent after the warning clears. This check
        # follows the game signal and does not invent a mandatory headcount.
        self.reader.order_low_units.return_value = False
        self.assertEqual(self.commit(), "pending")
        self.assertEqual(self.device.taps, [s.SEND])

    def test_low_unit_warning_matches_only_the_native_footer_label(self):
        frame = object()
        read = s.Reader.__new__(s.Reader)
        read.order_text = Mock(return_value=[("Unit numbers are low", 1260.5, 665.7)])
        self.assertTrue(read.order_low_units(frame))
        for text, x, y in (("Unit numbers are low", 1300, 530),
                           ("Unit numbers are low", 520, 662),
                           ("Unit numbers are low (old)", 1260, 666),
                           ("Unit numbers are low", 1260, 710)):
            read.order_text.return_value = [(text, x, y)]
            self.assertFalse(read.order_low_units(frame))
    def test_expired_underfilled_army_can_reconcile_in_town_before_refill(self):
        plan = {**PLAN, "session_id": "current",
                "selection": {"include": ["Isildur", "Balin"]}}
        s.write_json("plan.json", plan)
        self.bot.reload()
        self.bot.local_home = FIXTURE_HOME
        driver = self.bot.maintenance_driver = Mock(opened="Army", kinds={"refill"}, native_refill=True)
        old = {"binding": self.bot.binding, "session_id": "current", "commander": "Isildur",
               "coordinates": [119, 340], "home": list(FIXTURE_HOME), "cost": 10,
               "attempted_at": TIME - 450, "eta_at": TIME - 300, "march_seconds": 269}
        active = {**old, "commander": "Balin", "coordinates": [120, 340], "attempted_at": TIME - 5,
                  "eta_at": TIME + 90}
        self.bot.save_journal(None, [], {"current": {"binding": self.bot.binding, "reserved_stamina": 20}},
                              [old, active])
        self.assertEqual(self.bot.maintenance_roster()["named"], {"isildur"})
        self.assertEqual(self.bot.qualify_refill("Isildur"), "maintenance")
        self.assertEqual(self.bot.qualify_refill("Balin"), "skip")
        self.bot.shot()

        driver.inspect_in_town_army.return_value = None
        self.assertFalse(self.bot.requalify_expired_refill(driver, "Isildur"))
        driver.inspect_in_town_army.return_value = {"panel": "army_in_town", "commander": "Balin"}
        self.assertFalse(self.bot.requalify_expired_refill(driver, "Isildur"))
        self.assertEqual(self.journal()["marches"], [old, active])

        driver.inspect_in_town_army.return_value = {"panel": "army_in_town", "commander": "Isildur"}
        self.now += 2
        self.assertFalse(self.bot.requalify_expired_refill(driver, "Isildur"))
        self.bot.shot()
        self.bot.leave_maintenance = Mock(return_value=True)
        self.bot.report = Mock()

        def check_native_refill(kind, plan, revision, adapter, control, *, subject, roster):
            self.assertEqual((kind, subject), ("refill", "isildur"))
            self.assertIs(adapter, driver)
            self.assertEqual(self.journal()["marches"], [active])
            return "fixture refill observed"

        self.bot.maintenance.step = Mock(side_effect=check_native_refill)
        self.assertFalse(self.bot.handle_maintenance(only="refill"))
        self.bot.maintenance.step.assert_called_once()
        driver.inspect_in_town_army.reset_mock()
        self.assertFalse(self.bot.requalify_expired_refill(driver, "Balin"))
        driver.inspect_in_town_army.assert_not_called()

        data = self.journal()
        self.assertEqual(data["marches"], [active])
        self.assertEqual(data["receipts"], [])
        self.assertEqual(data["sessions"]["current"]["reserved_stamina"], 20)
        archive, = data["sessions"]["current"]["unverified_battles"]
        self.assertEqual(archive, {**old, "outcome": None, "losses": None, "requalified_at": self.now,
                                   "own_outfit_observed_at": self.now})
        self.assertEqual(self.device.taps, [])

    def test_outbound_budget_uses_the_report_without_replaying_the_order(self):
        s.write_json("plan.json", {**PLAN, "selection": {"max_concurrent": 2}})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.now += 90

        def unreadable(_):
            raise s.ScreenStalled("confirmation limit")

        self.bot.confirm_active_march = unreadable
        self.bot.wait_for_screen = lambda expected, limit=0: "map"
        self.bot.reconcile_dispatch(pending)
        self.assertEqual(self.journal()["pending"], pending)
        self.assertEqual(self.device.taps, [s.SEND])
        self.now = pending["attempted_at"] + pending["march_seconds"]
        self.reader.current_sweep_finished = lambda frame, order: True
        self.bot.reconcile_dispatch(pending)
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.journal()["receipts"][0]["result"], "victory")
        self.assertEqual(self.device.taps, [s.SEND, s.BACK])

    def test_report_requires_current_completion_and_never_reopens_unreadable_match(self):
        self.assertEqual(self.commit(), "pending")
        order = self.journal()["pending"]
        self.device.frame = "map"
        self.now += 300
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.bot.check_reports = Mock(return_value=False)
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.bot.check_reports.assert_not_called()
        self.reader.current_sweep_finished.return_value = True
        self.now += 3
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.bot.check_reports.assert_called_once()
        held, = self.journal()["marches"]
        self.assertIsNone(self.journal()["pending"])
        self.assertIsNotNone(held["report_checked_at"])
        self.assertEqual(self.journal()["receipts"], [])
        self.now += 300
        restarted = self.make_bot()
        restarted.check_reports = Mock(side_effect=AssertionError("duplicate report entry"))
        self.assertFalse(restarted.check_due_report(held, quick=True))
        restarted.check_reports.assert_not_called()

    def test_bound_shortcut_does_not_open_reports_without_the_exact_return_route(self):
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 100,
                 "report_badge_before": 8, "shortcut_portrait": [0] * 75}
        self.bot.save_journal(None, [], marches=[order])
        self.now = TIME + 100
        self.device.frame = "map"
        self.reader.report_badge = lambda frame: 10
        self.reader.matching_return_shortcut = Mock(return_value=445)
        self.reader.current_sweep_finished = Mock(return_value=False)
        self.bot.wait_for = lambda predicate, limit: None
        self.bot.check_reports = Mock(return_value=False)

        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.now += 3
        self.assertFalse(self.bot.check_due_report(order, quick=True))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 445)])
        self.bot.check_reports.assert_not_called()
        self.assertEqual(self.journal()["marches"], [order])

    def test_search_yields_at_the_next_map_card_for_a_bound_current_return(self):
        s.write_json("plan.json", {**PLAN, "selection": {"max_concurrent": 2}})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 100,
                 "report_badge_before": 11, "shortcut_portrait": [0] * 75}
        self.bot.save_journal(None, [], marches=[order])
        self.now = order["eta_at"] - 3
        self.device.frame = "map"
        self.bot.shot()
        self.reader.report_badge = lambda frame: 12 if frame == "candidate map" else 11
        self.reader.screen = lambda frame: "map" if frame in ("candidate map", "exact return") else frame
        self.reader.matching_return_shortcut = Mock(return_value=445)
        self.reader.current_sweep_finished = lambda frame, pending: frame == "exact return" and pending == order
        self.bot.check_reports = Mock(return_value=True)
        self.bot.try_send = Mock(side_effect=AssertionError("a current return must be handled before opening Choose Army"))

        def candidates(_rules):
            self.now = order["eta_at"] + 6
            self.device.frame = "candidate map"
            self.bot.shot()
            yield MOB

        original_tap = self.device.tap

        def tap(x, y):
            original_tap(x, y)
            if (x, y) == s.pt(58, 445):
                self.device.frame = "exact return"

        self.bot.candidates = candidates
        self.device.tap = tap
        self.bot.cycle()
        self.bot.check_reports.assert_not_called()
        self.bot.try_send.assert_not_called()
        self.assertEqual(self.device.taps, [s.SEND])

        self.bot.cycle()
        self.bot.check_reports.assert_called_once()
        checked = self.bot.check_reports.call_args.args[0]
        self.assertEqual((checked["commander"], checked["coordinates"]), (order["commander"], order["coordinates"]))
        self.assertEqual(checked["report_checked_at"], self.now)
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 445)])
        self.assertFalse(self.bot.check_observed_reports(self.journal()["marches"], quick=True, focus_due=True))
        self.bot.check_reports.assert_called_once()

    def test_exact_current_return_is_read_before_navigating_to_confirm_another_order(self):
        s.write_json("plan.json", {**PLAN, "selection": {"max_concurrent": 2}})
        self.bot.reload()
        self.assertEqual(self.commit(), "pending")
        returning = {**self.journal()["pending"], "eta_at": TIME + 100}
        pending = {**returning, "commander": "Balin", "coordinates": [121, 340], "attempted_at": TIME + 98}
        self.bot.save_journal(pending, [], marches=[returning])
        self.now = returning["eta_at"] + 1
        self.device.frame = "exact return"
        self.bot.shot()
        self.reader.current_sweep_finished = lambda frame, order: frame == "exact return" and order == returning
        self.bot.confirm_active_march = Mock(side_effect=AssertionError("do not leave an exact current return"))
        self.bot.check_reports = Mock(return_value=True)

        self.bot.reconcile_dispatch(pending)

        self.bot.check_reports.assert_called_once()
        self.assertEqual(self.bot.check_reports.call_args.args[0]["commander"], returning["commander"])
        self.assertEqual(self.journal()["pending"], pending)
        self.assertEqual(self.device.taps, [s.SEND])

    def test_early_badge_from_another_battle_allows_one_post_eta_return_check(self):
        self.assertEqual(self.commit(), "pending")
        first = {**self.journal()["pending"], "eta_at": TIME + 100,
                 "report_badge_before": 11, "shortcut_portrait": [0] * 75}
        second = {**first, "commander": "Balin", "coordinates": [121, 340], "attempted_at": TIME + 1,
                  "eta_at": TIME + 104, "shortcut_portrait": [100] * 75}
        self.bot.save_journal(None, [], marches=[first, second])
        self.reader.report_badge = lambda frame: 12
        self.reader.matching_return_shortcut = lambda frame, portrait: 445 if portrait == first["shortcut_portrait"] else 525
        self.reader.current_sweep_finished = lambda frame, order: frame == "first return" and order == first
        self.bot.check_reports = Mock(return_value=True)
        original_tap = self.device.tap

        def tap(x, y):
            original_tap(x, y)
            if (x, y) == s.pt(58, 445) and self.now >= first["eta_at"]:
                self.device.frame = "first return"

        self.device.tap = tap
        self.bot.wait_for = lambda predicate, limit: frame if predicate(frame := self.bot.shot()) else None

        def observe(at):
            self.now = at
            self.device.frame = "map"
            self.bot.shot()
            return self.bot.check_observed_reports(self.journal()["marches"], quick=True, focus_due=True)

        self.assertFalse(observe(first["eta_at"] - 1))
        self.assertFalse(observe(first["eta_at"] - .5))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 445)])
        self.bot.check_reports.assert_not_called()
        self.assertTrue(observe(first["eta_at"] + 2))
        self.bot.check_reports.assert_called_once()
        self.assertEqual(self.bot.check_reports.call_args.args[0]["commander"], first["commander"])
        self.assertFalse(observe(second["eta_at"] - 1))
        self.assertFalse(observe(second["eta_at"] + 1))
        self.assertFalse(observe(second["eta_at"] + 2))
        self.assertFalse(observe(second["eta_at"] + 60))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 445), s.pt(58, 445), s.pt(58, 525), s.pt(58, 525)])
        self.bot.check_reports.assert_called_once()

    def test_one_rail_frame_schedules_all_known_marches_without_tapping_for_a_countdown(self):
        self.device.frame = "map"
        self.bot.shot()
        self.bot.search_scene = Mock(return_value="map")
        self.bot.last_frame_at = TIME
        self.bot.frame_received_at = self.bot.monotonic()
        orders = [
            {"commander": name, "binding": self.bot.binding, "attempted_at": TIME - i,
             "eta_at": TIME + seconds, "shortcut_portrait": [i] * 75, "report_checked_at": None}
            for i, (name, seconds) in enumerate((("Dáin Ironfoot", 95), ("Balin", 33)), 20)
        ]
        self.bot.journal["marches"] = orders
        self.reader.march_rail_matches = Mock(return_value={
            orders[0]["attempted_at"]: (368, 95), orders[1]["attempted_at"]: (527, 33)})
        self.bot.observe_march_rail_due()
        self.reader.march_rail_matches.assert_called_once_with(
            "map", {order["attempted_at"]: order["shortcut_portrait"] for order in orders})
        self.assertAlmostEqual(self.bot.next_report_at(), TIME + 31)
        self.assertEqual(self.device.taps, [])

    def test_outbound_concurrency_documents_exact_distinct_marches_in_one_frame(self):
        self.device.frame = "map"
        self.bot.shot()
        self.bot.search_scene = Mock(return_value="map")
        self.bot.observe_event = Mock()
        self.bot.last_frame_at = TIME
        self.bot.frame_received_at = self.bot.monotonic()
        self.bot.journal["marches"] = [
            {"commander": name, "binding": self.bot.binding, "attempted_at": TIME - index,
             "coordinates": [1020 + index, 1200], "eta_at": TIME + seconds,
             "shortcut_portrait": [index] * 75, "report_checked_at": None,
             "dispatch_unverified": name == "Faramir"}
            for index, (name, seconds) in enumerate((("DÃ¡in Ironfoot", 95), ("Balin", 33),
                                                     ("Isildur", 34), ("Faramir", 42)), 20)
        ]
        self.reader.march_rail_matches = Mock(return_value={TIME - 20: (360, 95), TIME - 21: (445, 33),
                                                           TIME - 22: (525, 34), TIME - 23: (605, 42)})
        self.reader.march_rail_activity = Mock(return_value=((360, 95, "marching"), (445, 33, "marching"),
                                                           (525, 34, "draw"), (605, 42, "marching")))
        self.bot.observe_march_rail_due()
        self.bot.observe_march_rail_due()
        self.bot.observe_event.assert_called_once_with(
            "outbound_overlap", verified=True, observed_at=TIME,
            marches=[{"attempted_at": TIME - 21, "commander": "Balin", "coordinates": [1041, 1200],
                      "remaining_seconds": 33},
                     {"attempted_at": TIME - 20, "commander": "DÃ¡in Ironfoot", "coordinates": [1040, 1200],
                      "remaining_seconds": 95}])
        self.assertEqual(self.device.taps, [])

    @unittest.skipUnless(os.getenv("RTW_RAIL_REPLAY_DIR"), "saved four-march rail was not supplied")
    def test_saved_four_march_rail_leaves_ready_search_on_map_without_focusing_marches(self):
        root = Path(os.environ["RTW_RAIL_REPLAY_DIR"])
        frame = s.cv2.imread(str(root / "frame-1798883666975198.jpg"))
        self.assertIsNotNone(frame)
        saved = json.loads((root / "observed-orders.json").read_text(encoding="utf-8"))
        live = s.Reader(2)
        expected = {"Dáin Ironfoot": 95, "Gandalf the White": 44, "Balin": 33}
        portraits = {s.normalized(entry["commander"]): entry["shortcut_portrait"] for entry in saved
                     if entry.get("shortcut_portrait")}
        self.reader.march_rail_matches = live.march_rail_matches
        self.device.frame = frame
        self.bot.shot()
        self.bot.search_scene = lambda im: "map"
        self.assertEqual([seconds for _, seconds, _ in live.march_rail_frame(frame)], [95, 44, 33, 24])
        self.bot.journal["marches"] = [
            {"commander": name, "binding": self.bot.binding, "attempted_at": TIME - i,
             "eta_at": TIME + seconds, "report_checked_at": None,
             "shortcut_portrait": portraits[s.normalized(name)], "coordinates": [1020 + i, 1200]}
            for i, (name, seconds) in enumerate(expected.items(), 20)]
        self.bot.can_inspect_sweeps = lambda: True
        self.bot.start_session = lambda: None
        self.bot.restore_search = lambda: None
        self.bot.candidates = lambda rules: iter([MOB])
        self.bot.try_send = Mock(return_value="pending")
        self.bot.cycle()
        self.bot.try_send.assert_called_once_with(MOB)
        self.assertAlmostEqual(self.bot.next_report_at(), TIME + 31)
        self.assertEqual(self.device.taps, [])

    def test_send_footer_transition_does_not_end_outbound_confirmation_early(self):
        self.assertEqual(self.commit(), "pending")
        order = self.journal()["pending"]
        self.device.frame = "closing send footer"
        self.bot.shot()
        self.reader.screen = lambda frame: "map"
        self.reader.army_order_footer_visible = lambda frame: frame == "closing send footer"
        self.reader.observed_sweeping_marches = lambda frame: (
            [dict(commander=order["commander"], coordinates=order["coordinates"], remaining_seconds=277)]
            if frame == "settled map" else [])

        def wait_to_settle(*, limit):
            self.now += 1
            self.device.frame = "settled map"
            return self.bot.shot()

        self.bot.wait_for_search_surface = Mock(side_effect=wait_to_settle)
        self.assertTrue(self.bot.confirm_active_march(order))
        self.assertIsNone(self.journal()["pending"])
        active, = self.journal()["marches"]
        self.assertEqual((active["commander"], active["coordinates"]), (order["commander"], order["coordinates"]))
        self.assertEqual(self.device.taps, [s.SEND])
        self.bot.wait_for_search_surface.assert_called_once_with(limit=3)

    def test_one_unsettled_send_footer_retry_preserves_the_uncertain_order(self):
        self.assertEqual(self.commit(), "pending")
        order = self.journal()["pending"]
        self.device.frame = "closing send footer"
        self.bot.shot()
        self.reader.screen = lambda frame: "map"
        self.reader.army_order_footer_visible = lambda frame: frame == "closing send footer"
        self.bot.wait_for_search_surface = Mock(return_value=None)

        self.assertFalse(self.bot.confirm_active_march(order))
        self.assertFalse(self.bot.confirm_active_march(order))
        self.assertEqual(self.journal()["pending"], order)
        self.assertEqual(self.device.taps, [s.SEND])
        self.bot.wait_for_search_surface.assert_called_once_with(limit=3)

    def test_ambiguous_new_rail_allows_one_refresh_and_no_march_taps(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.device.frame = "map"
        self.reader.active_march_shortcuts = Mock()
        self.reader.unassigned_march_shortcuts = Mock(return_value=[604, 525])
        self.reader.focused_march = lambda im: None
        self.reader.observed_sweeping_marches = lambda im: []
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.assertEqual(self.reader.unassigned_march_shortcuts.call_count, 2)
        self.assertEqual(self.bot.outbound_report_fallback, pending["attempted_at"])
        self.assertEqual(self.device.taps, [s.SEND])

    def test_early_return_detail_requires_exact_portrait_and_fresh_battle_cue(self):
        self.device.frame = "map"
        frame = self.bot.shot()
        self.bot.search_scene = Mock(return_value="map")
        order = {"commander": "Balin", "binding": self.bot.binding, "attempted_at": TIME - 20,
                 "eta_at": TIME + 40, "shortcut_portrait": [50] * 75, "report_checked_at": None,
                 "report_badge_before": 5}
        self.reader.report_badge = Mock(return_value=5)
        self.reader.matching_return_shortcut = Mock(return_value=527)
        self.reader.march_rail_activity = Mock(return_value=((527, 20, "returning_victory"),))
        self.assertIsNone(self.bot.report_return_shortcut(frame, order))
        self.reader.report_badge.return_value = 6
        for unproven in ("draw", "marching", None):
            self.reader.march_rail_activity.return_value = ((527, 20, unproven),)
            self.assertIsNone(self.bot.report_return_shortcut(frame, order))
        self.reader.march_rail_activity.return_value = ((448, 40, "returning_victory"),
                                                       (527, 20, "returning_defeat"))
        self.assertIsNone(self.bot.report_return_shortcut("previous map", order))
        self.assertEqual(self.bot.report_return_shortcut(frame, order), 527)
        self.assertEqual(self.device.taps, [])

    def test_workflow_recheck_before_return_focus_does_not_consume_the_only_tap(self):
        self.device.frame = "map"
        frame = self.bot.shot()
        order = {"commander": "Balin", "binding": self.bot.binding, "attempted_at": TIME - 110,
                 "eta_at": TIME - 1, "shortcut_portrait": [50] * 75, "report_badge_before": 5}
        self.reader.report_badge = Mock(return_value=6)
        self.reader.matching_return_shortcut = Mock(return_value=527)
        self.reader.march_rail_activity = Mock(return_value=((527, 30, "returning_victory"),))
        self.reader.current_sweep_finished = lambda image, _: image == "bound return"
        self.bot.search_scene = Mock(return_value="map")

        with patch.object(self.bot, "workflow_checkpoint", side_effect=s.WorkflowRecheck("verify after idle")):
            with self.assertRaises(s.WorkflowRecheck):
                self.bot.focus_due_return(frame, order)
        self.assertEqual(self.device.taps, [])
        self.assertNotIn(order["attempted_at"], self.bot.focused_return_orders)

        def select(x, y):
            self.device.taps.append((x, y))
            self.device.frame = "bound return"

        self.device.tap = select
        self.assertEqual(self.bot.focus_due_return(self.bot.shot(), order), "bound return")
        self.assertIn(order["attempted_at"], self.bot.focused_return_orders)
        self.assertIsNone(self.bot.focus_due_return(self.bot.shot(), order))
        self.assertEqual(self.device.taps, [s.pt(58, 527)])

    def test_verified_draw_rail_schedules_next_round_and_leaves_other_army_ready(self):
        self.assertEqual(self.commit(), "pending")
        order = {**self.journal()["pending"], "eta_at": TIME + 100,
                 "report_badge_before": 5, "shortcut_portrait": [50] * 75}
        self.bot.save_journal(None, [], marches=[order])
        self.now = TIME + 110
        self.device.frame = "map"
        frame = self.bot.shot()
        self.reader.report_badge = Mock(return_value=6)
        self.reader.matching_return_shortcut = Mock(return_value=527)
        self.reader.march_rail_matches = Mock(return_value={order["attempted_at"]: (527, 90)})
        self.reader.march_rail_activity = Mock(return_value=((527, 90, "draw"),))
        self.assertIsNone(self.bot.report_return_shortcut(frame, order))
        self.bot.can_inspect_sweeps = lambda: True
        self.bot.restore_search = lambda: None
        self.bot.candidates = lambda rules: iter([MOB])
        self.bot.try_send = Mock(return_value="pending")
        self.bot.cycle()
        retained = self.journal()["marches"][0]
        self.assertEqual(retained["engaged_until"], TIME + 200)
        self.assertEqual(self.bot.next_report_at(), TIME + 198)
        self.assertEqual(self.journal()["receipts"], [])
        self.bot.try_send.assert_called_once_with(MOB)
        self.assertEqual(self.device.taps, [s.SEND])

    @unittest.skipUnless(os.getenv("RTW_RAIL_STATUS_FIXTURES"), "saved draw rail was not supplied")
    def test_native_draw_retains_the_bound_badge_region_without_focusing_the_row(self):
        from decision_evidence import DecisionEvidence

        root = Path(os.environ["RTW_RAIL_STATUS_FIXTURES"])
        self.device.frame = s.cv2.imread(str(root / "shire-sweep-priority-f20138b/frame-11.jpg"))
        self.assertIsNotNone(self.device.frame)
        evidence = self.bot.decision_evidence = DecisionEvidence(Path(s.P(".tmp/decision-evidence")))
        self.addCleanup(evidence.close)
        self.bot.r = s.Reader(inference_threads=2)
        frame = self.bot.shot()
        row, seconds, _ = next(rail for rail in self.bot.r.march_rail_activity(frame) if rail[2] == "draw")
        portrait = self.bot.r.march_shortcut_portrait(frame, row)
        order = {"commander": "Isildur", "binding": self.bot.binding, "attempted_at": TIME - 100,
                 "eta_at": TIME - 1, "coordinates": [120, 340], "shortcut_portrait": portrait,
                 "session_id": self.bot.plan.get("session_id")}
        self.bot.journal["marches"] = [order]
        self.bot.observe_march_rail_due()
        self.assertEqual(self.bot.journal["marches"][0]["engaged_until"], TIME + seconds)
        self.assertEqual(self.device.taps, [])
        evidence.close()
        with ZipFile(evidence.directory / "return-refused.zip") as bundle:
            recorded, = json.loads(bundle.read("manifest.json"))["frames"]
            self.assertEqual(recorded["first_unmet_gate"], "return_rail_status")
            self.assertEqual(recorded["gates"]["return_rail_status"]["regions"],
                             [["Status badge", *self.bot.r.march_shortcut_badge_bounds(frame, row)]])
            self.assertIn(recorded["annotated_file"], bundle.namelist())

    def test_rail_timer_does_not_postpone_unmatched_completion(self):
        self.device.frame = "map"
        self.bot.shot()
        self.bot.search_scene = Mock(return_value="map")
        order = {"commander": "Balin", "binding": self.bot.binding, "attempted_at": TIME - 20,
                 "eta_at": TIME + 20, "shortcut_portrait": [50] * 75, "report_checked_at": None}
        self.bot.journal["marches"] = [order]
        self.reader.march_rail_matches = Mock(return_value={TIME - 20: (527, 180)})
        self.bot.observe_march_rail_due()
        self.assertEqual(self.bot.next_report_at(), TIME - 15)
        self.assertEqual(self.device.taps, [])

    @unittest.skipUnless(os.getenv("RTW_RETURN_SHORTCUT_FIXTURES"), "saved march frames were not supplied")
    def test_saved_balin_portrait_follows_row_change_and_badge_increments(self):
        root = Path(os.environ["RTW_RETURN_SHORTCUT_FIXTURES"])
        reader = s.Reader(2, shared_order_ocr=True)
        images = [s.cv2.imread(str(root / name)) for name in (
            "balin-outbound.jpg", "before-balin-arrival.jpg", "balin-return-shortcut.jpg", "badge-ten.jpg")]
        portrait = reader.outbound_shortcut_portrait(images[0], 94)
        self.assertIsNotNone(portrait)
        legacy_portrait = reader.march_shortcut_portrait(images[0], 366)
        for signature in (portrait, legacy_portrait):
            for im, expected in zip(images[:3], (366, 445, 366)):
                self.assertAlmostEqual(reader.matching_return_shortcut(im, signature), expected, delta=5)
        self.assertEqual([reader.report_badge(im) for im in images], [8, 8, 9, 10])

    @unittest.skipUnless(os.getenv("RTW_RETURN_SHORTCUT_FIXTURES"), "saved march frames were not supplied")
    def test_saved_outbound_shortcut_ranks_verified_balin_after_the_unassigned_army(self):
        root = Path(os.environ["RTW_RETURN_SHORTCUT_FIXTURES"])
        reader = s.Reader(2, shared_order_ocr=True)
        balin = s.cv2.imread(str(root / "balin-outbound.jpg"))
        two_marches = s.cv2.imread(str(root / "two-march-countdowns.jpg"))
        portrait = reader.outbound_shortcut_portrait(balin, 94)
        self.assertIsNotNone(portrait)
        self.assertAlmostEqual(reader.matching_return_shortcut(two_marches, portrait), 445, delta=5)
        active = reader.active_march_shortcuts(two_marches, 80)
        self.assertEqual(len(active), 2)
        self.assertGreater(active[0], active[1])
        ranked = reader.prioritized_march_shortcuts(two_marches, 80, [portrait])
        self.assertEqual(ranked, active[::-1])

    @unittest.skipUnless(os.getenv("RTW_DAIN_RETURN_FIXTURE"), "saved Dáin return was not supplied")
    def test_saved_dain_return_reads_eleven_and_binds_exact_route(self):
        reader = s.Reader(2, shared_order_ocr=True)
        frame = s.cv2.imread(os.environ["RTW_DAIN_RETURN_FIXTURE"])
        order = {"commander": "Dáin Ironfoot", "coordinates": [565, 942], "home": [566, 930],
                 "report_badge_before": 10}
        self.assertEqual(reader.report_badge(frame), 11)
        self.assertTrue(reader.current_sweep_finished(frame, order))
        self.assertFalse(reader.current_sweep_finished(frame, {**order, "coordinates": [565, 941]}))
        self.assertFalse(reader.current_sweep_finished(frame, {**order, "report_badge_before": 11}))

    def test_loss_cap_requires_exact_casualties_before_releasing_either_order(self):
        for pending, edited in ((True, False), (False, False), (False, True)):
            with self.subTest(pending=pending, edited=edited):
                self.check_loss_capped_overlapping_orders(pending, edited)

    def check_loss_capped_overlapping_orders(self, pending, edited):
        self.bot = self.make_bot()
        plan = {**PLAN, "session_id": "loss-cap", "selection": {"max_concurrent": 2}}
        capped = {**plan, "safety": {"max_session_losses": 200, "max_losses_per_battle": 100,
                                   "allowed_difficulties": ["evenly matched"]}}
        s.write_json("plan.json", capped)
        self.bot.reload()
        self.bot.save_journal(None, [], {}, [])
        self.bot.start_session()
        first = {"binding": self.bot.binding, "plan_revision": self.bot.revision, "session_id": "loss-cap",
                 "commander": "Isildur", "level": 40, "coordinates": [120, 340], "attempted_at": TIME,
                 "cost": 10, "march_seconds": 194, "loss_reservation": 100}
        if edited:
            first["requires_exact_losses"] = True
            s.write_json("plan.json", plan)
            self.bot.reload()
        second = {**first, "commander": "Balin", "coordinates": [121, 340], "attempted_at": TIME + 5,
                  "eta_at": TIME + 299}
        self.bot.save_journal(first if pending else None, [], marches=[second] if pending else [first, second])
        self.now = TIME + 194
        self.device.frame = "reports"
        self.device.taps.clear()
        self.reader.battle_detail = lambda frame: {
            "commander": "Isildur", "coordinates": [120, 340], "level": 40, "reported_at": TIME + 57}
        self.reader.battle_evidence = lambda frame: ({"commander_xp": 39988}, None)
        self.reader.battle_chart = lambda frame: frame == "chart"
        self.reader.battle_chart_losses = Mock(return_value=None)
        original = self.journal()
        self.assertFalse(self.bot.check_reports(first, quick=True))
        self.assertEqual(self.journal(), original)
        self.assertEqual(self.device.taps, [s.BATTLE_CHART, s.BATTLE_CHART_CLOSE])
        self.now += 15
        self.reader.battle_chart_losses.return_value = {"wounded": 48, "dead": 74, "removed_from_army": 122}
        self.assertTrue(self.bot.check_reports(first, quick=True))
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.journal()["marches"], [second])
        self.assertEqual(self.journal()["receipts"][0]["losses"], 122)
        totals = self.bot.session()["totals"]
        self.assertEqual(totals["losses"], {"known_total": 122, "verified_receipts": 1, "unreadable_receipts": 0})
        self.assertEqual(totals["rewards"]["gems"]["unreadable_receipts"], 1)
        self.assertFalse(self.bot.check_reports(first, quick=True))
        self.assertFalse(self.bot.check_reports(second, quick=True))
        self.assertEqual(len(self.device.taps), 4)
        self.assertEqual(len(self.journal()["receipts"]), 1)
        if edited:
            s.write_json("plan.json", capped)
            self.bot.reload()
        with patch.object(s, "comparable_reports", return_value=[{"losses": 20, "result": "victory"}]):
            self.assertEqual(self.bot.matchup(ROW, MOB, 51810, 10, 194, "evenly matched")[0],
                             "insufficient verified session loss budget")

    def test_badge_increase_without_matching_return_does_not_signal_completion(self):
        reader = s.Reader.__new__(s.Reader)
        reader.report_badge = Mock(return_value=7)
        route = {"commander": "Isildur", "source": [120, 340], "destination": [315, 480]}
        reader.focused_march_route = Mock(return_value=route)
        order = {"commander": "Isildur", "coordinates": [120, 340], "home": [315, 480], "report_badge_before": 6}
        self.assertTrue(reader.current_sweep_finished(None, order))
        for bad_route in (None, {**route, "commander": "Balin"}, {**route, "source": [121, 340]},
                          {**route, "destination": [120, 340]}):
            reader.focused_march_route.return_value = bad_route
            self.assertFalse(reader.current_sweep_finished(None, order))
        reader.focused_march_route.return_value = route
        reader.report_badge.return_value = 6
        self.assertFalse(reader.current_sweep_finished(None, order))

    def test_empty_search_does_not_open_old_reports_when_another_army_can_sweep(self):
        s.write_json("plan.json", {**PLAN, "selection": {"include": ["Isildur", "Balin"]}})
        self.bot.journal["receipts"] = [{"commander": "Isildur", "loss_review_pending": True,
                                        "binding": self.bot.binding}]
        self.bot.report = lambda state, **_: setattr(self.bot, "state", state)
        self.bot.candidates = lambda rules: iter(())
        self.bot.cycle()
        self.assertEqual(self.bot.state, "no eligible search verified for this plan")
        self.assertEqual(self.device.taps, [])

    def test_outbound_shortcuts_skip_wrong_focus_without_waiting_for_its_timer(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        wrong = {"commander": "Gandalf the Grey", "coordinates": [901, 202]}
        own = {"commander": "Isildur", "coordinates": [120, 340]}
        self.device.frame = "map"
        self.reader.active_march_shortcuts = lambda frame, latest: {
            "map": [470, 387], "wrong": [625, 470],
        }[frame]
        self.reader.focused_march = lambda frame: {"map": None, "wrong": wrong, "own": own}[frame]
        self.reader.observed_sweeping_marches = lambda frame: (
            [{**own, "remaining_seconds": 82}] if frame == "own" else [])
        views = iter(("wrong", "own"))

        def wait_for(predicate, limit):
            self.device.frame = next(views)
            current = self.bot.shot()
            self.assertTrue(predicate(current))
            return current

        self.bot.wait_for = wait_for
        self.assertTrue(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 470), s.pt(58, 625)])

    def test_outbound_prioritizes_fifth_march_without_reopening_four_verified_commanders(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        slots = (366, 445, 525, 604, 684)
        four = [{**pending, "commander": name, "coordinates": [301 + i, 400],
                 "shortcut_portrait": [y] * 75}
                for i, (name, y) in enumerate(zip(("Balin", "Dáin", "Faramir", "Gandalf"),
                                                 slots[1:]))]
        self.bot.save_journal(pending, [], marches=four)
        self.device.frame = "map"
        self.reader.active_march_shortcuts = lambda frame, latest: list(reversed(slots))
        self.reader.matching_return_shortcut = lambda frame, portrait: portrait[0]
        self.reader.prioritized_march_shortcuts = s.Reader.prioritized_march_shortcuts.__get__(self.reader)
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        self.reader.focused_march = lambda frame: exact if frame == "own" else None
        self.reader.observed_sweeping_marches = lambda frame: (
            [{**exact, "remaining_seconds": 82}] if frame == "own" else [])

        def reveal_selected_shortcut(predicate, limit):
            self.assertEqual(self.device.taps[-1], s.pt(58, slots[0]))
            self.device.frame = "own"
            frame = self.bot.shot()
            self.assertTrue(predicate(frame))
            return frame

        self.bot.wait_for = reveal_selected_shortcut
        self.assertTrue(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, slots[0])])
        self.assertEqual(len(self.journal()["marches"]), 5)
        self.assertIsNone(self.journal()["pending"])

    def test_outbound_can_reconcile_the_last_of_eight_observed_shortcuts(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        rows = (323, 384, 449, 510, 571, 633, 698, 763)
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        routes = {str(y): {"commander": f"Other {i}", "coordinates": [320 + i, 450]}
                  for i, y in enumerate(rows[1:], 1)}
        routes[str(rows[0])] = exact
        self.device.frame = "map"
        self.reader.active_march_shortcuts = lambda frame, latest: list(reversed(rows))
        self.reader.focused_march = routes.get
        self.reader.observed_sweeping_marches = lambda frame: (
            [{**exact, "remaining_seconds": 82}] if frame == str(rows[0]) else [])
        tap = self.device.tap
        positions = {s.pt(58, y): str(y) for y in rows}

        def focus(*point):
            tap(*point)
            self.device.frame = positions[point]

        self.device.tap = focus
        self.assertTrue(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, *(s.pt(58, y) for y in reversed(rows))])
        march, = self.journal()["marches"]
        self.assertEqual(march["commander"], pending["commander"])
        self.assertEqual(march["coordinates"], pending["coordinates"])

    def test_outbound_does_not_retap_an_inspected_portrait_after_it_moves(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        wrong = {"commander": "Balin", "coordinates": [301, 450]}
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        self.device.frame = "map"
        portrait = [79] * 75
        self.reader.march_shortcut_portrait = lambda frame, y: portrait
        self.reader.matching_return_shortcut = lambda frame, signature: 737 if frame == "wrong" else None
        self.reader.active_march_shortcuts = lambda frame, latest: {"map": [763, 698], "wrong": [737, 667]}[frame]
        self.reader.focused_march = {"wrong": wrong, "own": exact}.get
        self.reader.observed_sweeping_marches = lambda frame: (
            [{**exact, "remaining_seconds": 82}] if frame == "own" else [])
        tap = self.device.tap

        def focus(*point):
            tap(*point)
            self.device.frame = {s.pt(58, 763): "wrong", s.pt(58, 667): "own"}[point]

        self.device.tap = focus
        self.assertTrue(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 763), s.pt(58, 667)])

    def test_outbound_skips_a_reflowed_shortcut_when_its_portrait_cannot_be_read(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        other = {"commander": "Balin", "coordinates": [301, 450]}
        self.device.frame = "map"
        self.reader.march_shortcut_portrait = lambda frame, y: [79] * 75 if frame == "map" else None
        self.reader.matching_return_shortcut = lambda frame, signature: None
        self.reader.march_shortcut_countdowns = lambda frame: {
            "map": [(763, 47), (698, 82)], "wrong": [(737, 46), (667, 81)],
        }[frame]
        self.reader.active_march_shortcuts = lambda frame, latest: [
            y for y, seconds in self.reader.march_shortcut_countdowns(frame) if seconds <= latest]
        self.reader.focused_march = {"wrong": other, "own": exact}.get
        self.reader.observed_sweeping_marches = lambda frame: [
            {**exact, "remaining_seconds": 80}] if frame == "own" else []
        tap = self.device.tap

        def focus(*point):
            tap(*point)
            self.now += 1
            self.device.frame = {s.pt(58, 763): "wrong", s.pt(58, 667): "own"}[point]

        self.device.tap = focus
        self.assertTrue(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 763), s.pt(58, 667)])
        self.assertEqual(self.journal()["marches"][0]["coordinates"], pending["coordinates"])

    def test_outbound_reobserves_equal_reflowed_timers_once_without_claiming_a_match(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.device.frame = "map"
        self.reader.screen = lambda frame: "map"
        self.reader.march_shortcut_countdowns = lambda frame: {
            "map": [(763, 47), (698, 47)], "wrong": [(737, 46), (667, 46)],
        }[frame]
        self.reader.active_march_shortcuts = lambda frame, latest: [
            y for y, seconds in self.reader.march_shortcut_countdowns(frame) if seconds <= latest]
        self.reader.focused_march = lambda frame: {"commander": "Balin", "coordinates": [301, 450]} if frame == "wrong" else None
        self.reader.observed_sweeping_marches = lambda frame: []
        tap = self.device.tap

        def focus(*point):
            self.assertEqual(point, s.pt(58, 763))
            tap(*point)
            self.now += 1
            self.device.frame = "wrong"

        self.device.tap = focus
        before = self.bot.capture_count
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.assertEqual(self.bot.capture_count - before, 3)
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 763)])
        self.assertEqual(self.journal()["pending"], pending)
        self.assertEqual(self.bot.outbound_report_fallback, pending["attempted_at"])

    def test_ambiguous_outbound_countdowns_cannot_reconcile_one_pending_order(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.device.frame = "map"
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        self.reader.observed_sweeping_marches = lambda frame: [
            {**exact, "remaining_seconds": 21}, {**exact, "remaining_seconds": 37},
        ]
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.assertEqual(self.journal()["pending"], pending)
        self.assertEqual(self.device.taps, [s.SEND])

    def test_outbound_preserves_exact_focus_when_its_timer_is_not_yet_readable(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        self.device.frame = "map"
        exact = {"commander": pending["commander"], "coordinates": pending["coordinates"]}
        self.reader.focused_march = lambda frame: exact if frame == "own" else None
        self.reader.active_march_shortcuts = lambda frame, latest: [445, 366]

        def unreadable_timer(predicate, limit):
            self.device.frame = "own"
            self.assertFalse(predicate(self.bot.shot()))
            return None

        self.bot.wait_for = unreadable_timer
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.taps, [s.SEND, s.pt(58, 445)])
        self.assertEqual(self.journal()["pending"], pending)

    def test_outbound_reuses_matching_current_post_send_frame(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        own = {"commander": pending["commander"], "coordinates": pending["coordinates"], "remaining_seconds": 82}
        self.now += 0.25
        self.device.frame = "observed outbound"
        current = self.bot.shot()
        self.device.shot = Mock(side_effect=AssertionError("current outbound needs no new capture"))
        self.reader.observed_sweeping_marches = Mock(return_value=[own])
        self.reader.report_badge = Mock(return_value=10)

        self.assertTrue(self.bot.confirm_active_march(pending))
        self.device.shot.assert_not_called()
        self.reader.observed_sweeping_marches.assert_called_once_with(current)
        self.reader.report_badge.assert_called_once_with(current)
        self.assertIsNone(self.journal()["pending"])
        self.assertEqual(self.journal()["marches"][0]["report_badge_before"], 10)
        self.assertEqual(self.device.taps, [s.SEND])

    def test_outbound_refreshes_after_input_or_expiry_and_keeps_unmatched_intent(self):
        self.assertEqual(self.commit(), "pending")
        pending = self.journal()["pending"]
        own = {"commander": pending["commander"], "coordinates": pending["coordinates"], "remaining_seconds": 82}
        self.reader.observed_sweeping_marches = lambda frame: [own] if frame == "old match" else []
        self.device.shot = Mock(return_value="unknown")
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.device.shot.assert_called_once_with()

        self.device.shot.reset_mock(return_value=True)
        self.device.shot.return_value = "old match"
        self.bot.shot()
        self.now += 1.6
        self.device.shot.return_value = "unknown"
        self.assertFalse(self.bot.confirm_active_march(pending))
        self.assertEqual(self.device.shot.call_count, 2)
        self.assertEqual(self.journal()["pending"], pending)
        self.assertEqual(self.journal()["marches"], [])
        self.assertEqual(self.device.taps, [s.SEND])

    def test_search_cache_restores_scoped_observations_and_expires(self):
        s.write_json("plan.json", {**PLAN, "session_id": "cache"})
        self.bot.reload()
        self.bot.restore_search()
        self.bot.empty["home", 40] = self.now
        self.bot.empty_search_scopes[(FIXTURE_HOME, 40)] = self.now
        self.bot.travel_observations["isildur", 120, 340] = (279, self.now)
        self.bot.save_search()
        other = self.make_bot()
        other.restore_search()
        self.assertIn(("home", 40), other.empty)
        self.assertTrue(other.same_scope_was_empty(FIXTURE_HOME, 35))
        self.assertIn(("isildur", 120, 340), other.travel_observations)
        self.now += 600
        other = self.make_bot()
        other.restore_search()
        self.assertEqual(other.empty, {})
        self.assertEqual(other.travel_observations, {})

    def test_fresh_home_origin_invalidates_stale_search_data_without_resetting_dispatch(self):
        s.write_json("plan.json", {**PLAN, "session_id": "move"})
        self.bot.reload()
        self.bot.restore_search()
        self.assertEqual(self.commit(), "pending")
        durable_journal = self.journal()
        self.bot.empty_search_scopes[(FIXTURE_HOME, 40)] = self.now
        self.bot.travel_observations["isildur", 120, 340] = (90, self.now)
        self.bot.save_search()

        restarted = self.make_bot()
        restarted.home_coordinates = None
        restarted.restore_search()
        self.assertEqual(restarted.travel_observations, {})

        restarted.home_coordinates = FIXTURE_HOME
        restarted.restore_search()
        self.assertTrue(restarted.same_scope_was_empty(FIXTURE_HOME, 40))
        self.assertIn(("isildur", 120, 340), restarted.travel_observations)
        self.device.frame = "map"
        self.reader.map_selection = lambda frame: ("settlement", (704, 126))
        self.reader.panel = lambda frame: frame

        def open_shire_search(upper_bound, *, frame):
            restarted.last_im = (40, (704, 126), None, None)
            return 40

        restarted.open_search = open_shire_search
        self.assertEqual(restarted.open_home_search(40), 40)
        self.assertFalse(restarted.empty_search_scopes)
        self.assertFalse(restarted.travel_observations)
        self.assertEqual(self.journal(), durable_journal)

    def test_new_dispatch_waits_for_a_verified_home_origin(self):
        self.bot.home_coordinates = None
        self.bot.open_home_search = lambda upper_bound: None
        self.bot.candidates = lambda rules: self.fail("A fresh search needs a verified home")
        self.bot.nap_until_work = lambda seconds: None
        self.bot.cycle()
        self.assertEqual(self.bot.state, "home search origin could not be verified")
        self.assertEqual(self.device.taps, [])

    def test_runner_lock_is_exclusive_across_processes(self):
        lock = s.P("runner.lock")
        command = [
            sys.executable, "-c",
            "import sys; from control import runner_lock; runner_lock(sys.argv[1]).__enter__()", lock,
        ]
        with runner_lock(lock):
            blocked = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("already owns", blocked.stderr)
        with runner_lock(lock):
            pass


class OcrTests(unittest.TestCase):
    def test_native_recall_accepted_notice_matches_only_the_used_item(self):
        import cv2

        capture = os.environ.get("RTW_RECALL_USED_CAPTURE")
        if not capture:
            self.skipTest("set RTW_RECALL_USED_CAPTURE to the retained recall use archive")
        reader = s.Reader()
        with ZipFile(capture) as evidence:
            manifest = json.loads(evidence.read("manifest.json"))
            frames = [s.recognition_frame(cv2.imdecode(np.frombuffer(evidence.read(row["file"]), np.uint8),
                                                       cv2.IMREAD_COLOR), 1920) for row in manifest["frames"]]
        item = "Recall Speed+ (5 minutes)"
        self.assertEqual(sum(reader.recall_item_used(frame, item) for frame in frames), 1)
        self.assertFalse(any(reader.recall_item_used(frame, "Universal Speed+ (5 minutes)") for frame in frames))

    def test_exact_local_navigation_frame_checks_modal_before_back(self):
        reader = s.Reader.__new__(s.Reader)
        reader.overworld_modal = Mock(return_value=None)
        reader.visible_back_control = Mock(return_value=(0.04, 0.04))
        reader.read_fixed_line = Mock(return_value="Army")
        reader.read = Mock(return_value=[])
        broad_scene = Mock(side_effect=AssertionError("exact local frame should skip broader detection"))
        frame = object()
        view = reader.navigation_view(frame, broad_scene)
        self.assertEqual((view.screen, view.point), ("army", (0.04, 0.04)))
        reader.visible_back_control.return_value = None
        self.assertIsNone(reader.navigation_view(frame, broad_scene).point)
        reader.read.return_value = [("Tip", 710, 246), ("OK", 860, 575)]
        self.assertEqual(reader.navigation_view(frame, broad_scene).screen, "blocked modal")
        reader.read_fixed_line.return_value = "Conscript"
        reader.read.return_value = [
            ("Tip", 710, 246), ("There are units about to be conscripted, exit anyway?", 710, 397),
            ("Cancel", 600, 575), ("OK", 860, 575),
        ]
        self.assertEqual(reader.navigation_view(frame, broad_scene),
                         s.NavigationView("conscript exit", "discard draft", s.pt(860, 575)))

    def test_conscript_discard_reads_its_dialog_over_the_fading_troop_cards(self):
        from navigation import conscript_discard

        # Same token centers as the two archived native frames after Back.
        visible = [("Tip", 726, 252), ("Guard of the", 539, 365),
                   ("There are units about to be conscripted, exit", 724, 388),
                   ("anyway?", 728, 419), ("Guardia", 1001, 431),
                   ("Cancel", 600, 568), ("OK", 857, 567)]
        self.assertEqual(conscript_discard(visible), (857, 567))
        mystery = [(text.replace("conscripted", "transferred"), x, y) for text, x, y in visible]
        self.assertIsNone(conscript_discard(mystery))
        self.assertIsNone(conscript_discard(visible + [("another action", 729, 430)]))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_conscript_discard_remains_exact_while_the_background_repaints(self):
        from zipfile import ZipFile

        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        with ZipFile(root / "shire-overnight-6978724/barracks-exit-0559/navigation-refused.zip") as evidence:
            manifest = json.loads(evidence.read("manifest.json"))
            views = []
            for row in manifest["frames"]:
                raw = np.frombuffer(evidence.read(row["file"]), np.uint8)
                frame = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
                views.append(reader.navigation_view(frame, lambda: reader.screen(frame)))
        self.assertEqual([view.screen for view in views], ["conscript", "conscript exit", "conscript exit"])
        for view in views[1:]:
            self.assertAlmostEqual(view.point[0], s.pt(860, 575)[0], delta=.01)
            self.assertAlmostEqual(view.point[1], s.pt(860, 575)[1], delta=.02)

    def test_native_settlement_anchors_remain_readable_during_map_exit(self):
        reader = s.Reader.__new__(s.Reader)
        reader.overworld_modal = Mock(return_value=None)
        reader.visible_back_control = Mock(return_value=None)
        reader.native_tip_visible = Mock(return_value=False)
        reader.read_fixed_line = Mock(side_effect=[None, "Main Hall", "Apothecary"])
        reader.read = Mock(return_value=[])
        broad_scene = Mock(side_effect=AssertionError("verified settlement anchors should skip broader detection"))
        frame = object()
        self.assertEqual(reader.navigation_view(frame, broad_scene), s.NavigationView("settlement", "back"))

        reader.read_fixed_line.side_effect = [None, "Main Hall", None]
        reader.army_order_footer_visible = Mock(return_value=False)
        reader.scene_ocr = None
        self.assertEqual(reader.navigation_view(frame, lambda: "map"), s.NavigationView("map"))

    def test_native_modal_requires_the_exact_heading_and_close_for_the_short_read(self):
        reader = s.Reader.__new__(s.Reader)
        reader.overworld_modal_close = Mock(return_value=(.95, .12))
        reader.read_fixed_line = Mock(return_value="Land Overview")
        reader.read = Mock(return_value=[])
        frame = object()

        self.assertEqual(reader.overworld_modal(frame), "land overview")
        reader.read.assert_not_called()
        reader.read_fixed_line.return_value = "Land Over"
        self.assertIsNone(reader.overworld_modal(frame))
        reader.read.assert_called_once_with(frame, 590, 105, 855, 144)
        reader.overworld_modal_close.return_value = None
        reader.read_fixed_line.return_value = "Land Overview"
        self.assertIsNone(reader.overworld_modal(frame))

    def test_map_toolbar_keeps_the_full_check_for_a_partial_read(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read_fixed_line = Mock(return_value="Commander Mathom")
        reader.read = Mock(return_value=[("Commander", 1120, 805)])
        frame = object()

        self.assertTrue(reader.world_map_menu_visible(frame))
        reader.read.assert_not_called()
        reader.read_fixed_line.return_value = "Commander"
        self.assertFalse(reader.world_map_menu_visible(frame))
        reader.read.assert_called_once()

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_complete_local_titles_skip_broader_recognition_on_retained_frames(self):
        from maintenance_live import GameMaintenance

        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        archive = root / "shire-overnight-6978724/barracks-exit-0559/navigation-refused.zip"
        reader = s.Reader(2)
        with ZipFile(archive) as evidence:
            frames = json.loads(evidence.read("manifest.json"))["frames"]
            raw = np.frombuffer(evidence.read(frames[0]["file"]), np.uint8)
            conscript = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
        barracks = s.recognition_frame(s.cv2.imread(str(
            root / "shire-integrated-fe360a0/training-0155/frame-03.jpg")), 1920)
        apothecary = s.recognition_frame(s.cv2.imread(str(
            root / "shire-full-roster-1/healing-selected-223-gauge.jpg")), 1920)
        actual = Mock(r=reader)
        driver = GameMaintenance(actual, s.pt, (.04, .04))
        for label, frame in (("Conscript", conscript), ("Barracks", barracks), ("Apothecary", apothecary)):
            with self.subTest(label=label):
                broad_scene = Mock(side_effect=AssertionError("complete local title should skip broad scene OCR"))
                self.assertEqual(reader.navigation_view(frame, broad_scene).screen, label.lower())
                with patch.object(reader, "read", wraps=reader.read) as broad:
                    self.assertTrue(driver.title(frame, label))
                    broad.assert_not_called()
                actual.observe_scene.assert_called_with(frame, label)
        self.assertFalse(driver.title(conscript, "Barracks"))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_owned_fort_map_and_search_share_the_exact_visible_toolbar(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        archive = root / "shire-overnight-ef7dc69/fort-0618/fort-survey.zip"
        reader = s.Reader(2)
        with ZipFile(archive) as evidence, patch.object(reader, "read", wraps=reader.read) as read:
            frames = json.loads(evidence.read("manifest.json"))["frames"]
            self.assertEqual(len(frames), 2)
            for row in frames:
                raw = np.frombuffer(evidence.read(row["file"]), np.uint8)
                frame = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
                self.assertTrue(reader.world_map_menu_visible(frame))
            read.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_training_exit_frames_distinguish_barracks_from_ready_back(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        archive = directory / "shire-overnight-99827da/training-exit-0706/navigation-refused.zip"
        reader = s.Reader(2)
        with ZipFile(archive) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            self.assertEqual(manifest["reason"], "maintenance exceeded its screen time budget")
            self.assertEqual(len(manifest["frames"]), 2)
            ready = []
            for retained in manifest["frames"]:
                array = np.frombuffer(bundle.read(retained["file"]), np.uint8)
                frame = s.recognition_frame(s.cv2.imdecode(array, s.cv2.IMREAD_COLOR), 1920)
                view = reader.navigation_view(frame, lambda: "unknown")
                self.assertEqual((view.screen, view.action), ("barracks", "back"))
                ready.append(view.point is not None)
        self.assertEqual(ready, [False, True])

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_army_order_reuses_the_exact_page_title_after_modal_checks(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        frame = s.recognition_frame(s.cv2.imread(str(
            root / "shire-qualification-5-280c146/army-dain-selected.jpg")), 1920)
        reader = s.Reader(2)
        broad_scene = Mock(side_effect=AssertionError("the complete Choose Army title already identifies the screen"))
        view = reader.navigation_view(frame, broad_scene)
        self.assertEqual(view, s.NavigationView("armies", "back", reader.visible_back_control(frame)))

    def test_pending_navigation_skips_only_a_matching_heading_without_live_controls(self):
        reader = s.Reader.__new__(s.Reader)
        reader.visible_back_control = Mock(return_value=None)
        reader.overworld_modal_close = Mock(return_value=None)
        reader.local_navigation_heading = Mock(return_value="Settlement")
        frame = object()
        self.assertTrue(reader.navigation_still_closing(frame, "settlement"))
        self.assertFalse(reader.navigation_still_closing(frame, "outfit"))
        reader.visible_back_control.return_value = (0.04, 0.04)
        self.assertFalse(reader.navigation_still_closing(frame, "settlement"))
        reader.visible_back_control.return_value = None
        reader.overworld_modal_close.return_value = (0.95, 0.12)
        self.assertFalse(reader.navigation_still_closing(frame, "settlement"))
        reader.overworld_modal_close.return_value = None
        reader.local_navigation_heading.return_value = "Conscript"
        self.assertFalse(reader.navigation_still_closing(frame, "conscript"))

    @unittest.skipUnless(os.getenv("RTW_SETTLEMENT_EXIT_CAPTURE"), "retained settlement exit bundle not supplied")
    def test_actual_settlement_exit_distinguishes_fading_city_and_settled_map(self):
        reader = s.Reader(2)
        with ZipFile(os.environ["RTW_SETTLEMENT_EXIT_CAPTURE"]) as replay:
            views = {}
            closing = []
            for name in sorted(n for n in replay.namelist() if n.endswith(".png")):
                image = s.cv2.imdecode(np.frombuffer(replay.read(name), dtype=np.uint8), s.cv2.IMREAD_COLOR)
                frame = s.recognition_frame(image, 1920)
                views[name] = reader.navigation_view(frame, lambda: reader.screen(frame))
                closing.append(reader.navigation_still_closing(frame, "settlement"))
        self.assertEqual(list(views.values()), [s.NavigationView("settlement", "back"), s.NavigationView("map")])
        self.assertEqual(closing, [True, False])

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_EXIT_CAPTURE"), "retained navigation exit bundle not supplied")
    def test_actual_departing_army_title_has_no_actionable_back(self):
        reader = s.Reader(2)
        with ZipFile(os.environ["RTW_NAVIGATION_EXIT_CAPTURE"]) as replay:
            entries = sorted(name for name in replay.namelist() if name.endswith(".png"))
            views = []
            closing = []
            for name in entries:
                image = s.cv2.imdecode(np.frombuffer(replay.read(name), dtype=np.uint8), s.cv2.IMREAD_COLOR)
                frame = s.recognition_frame(image, 1920)
                views.append(reader.navigation_view(frame, lambda: reader.screen(frame)))
                closing.append(reader.navigation_still_closing(frame, "army"))
        self.assertEqual([view.screen for view in views], ["army", "army"])
        self.assertIsNotNone(views[0].point)
        self.assertIsNone(views[1].point)
        self.assertEqual(closing, [False, True])

    @unittest.skipUnless(os.getenv("RTW_BARRACKS_EXIT_CAPTURE"), "retained Barracks exit bundle not supplied")
    def test_actual_barracks_prompt_requires_exact_discard_and_waits_while_tip_fades(self):
        reader = s.Reader(2)
        with ZipFile(os.environ["RTW_BARRACKS_EXIT_CAPTURE"]) as replay:
            report = json.loads(replay.read("manifest.json"))
            frames = {}
            for item in report["frames"]:
                image = s.cv2.imdecode(np.frombuffer(replay.read(item["file"]), dtype=np.uint8), s.cv2.IMREAD_COLOR)
                frames[item["frame"]] = s.recognition_frame(image, 1920)

        discard = next(row for row in report["inputs"] if row["position"][0] > 0.5)
        exact = frames[discard["frame"]]
        fade = next(frames[row["frame"]] for row in report["frames"] if row["after_input"] == discard["input_id"])
        broad = Mock(side_effect=AssertionError("native Tip should be read before broad scene classification"))
        view = reader.navigation_view(exact, broad)
        self.assertEqual((view.screen, view.action), ("conscript exit", "discard draft"))
        np.testing.assert_allclose(view.point, discard["position"], atol=.005, rtol=0)
        self.assertFalse(discard["mutation"])
        self.assertTrue(reader.navigation_still_closing(fade, "conscript exit"))
        self.assertFalse(reader.navigation_still_closing(fade, "army"))

    def test_native_land_overview_has_the_same_guarded_map_exit(self):
        capture = os.environ.get("RTW_FORT_CATALOG_CAPTURE")
        if not capture:
            self.skipTest("set RTW_FORT_CATALOG_CAPTURE to the retained Land Overview")
        reader = s.Reader(inference_threads=2)
        frame = s.recognition_frame(s.cv2.imread(capture), 1920)
        self.assertTrue(reader.land_overview_title(frame))
        navigation = reader.navigation_view(frame, "map")
        self.assertEqual((navigation.screen, navigation.action), ("land overview", "close native map panel"))
        self.assertEqual(navigation.point, (1217 / 1280, 91 / 720))
        catalog = reader.owned_fort_catalog(frame, "777slayer", (566, 930))
        self.assertEqual((catalog["count"], catalog["complete"], len(catalog["visible_forts"])), (20, False, 9))
        self.assertTrue(any(row["base"] == (565, 938) and row["access"] == "owned" for row in catalog["visible_forts"]))
        self.assertIsNone(reader.owned_fort_catalog(frame, "different player", (566, 930)))
        self.assertIsNone(reader.owned_fort_catalog(frame, "777slayer", (566, 931)))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_catalog_focus_highlights_the_owned_tile_before_the_card_opens(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(root / "shire-overnight-c682c6d/fort-ruins-0628/fort-survey.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            for row in manifest["frames"]:
                raw = np.frombuffer(archive.read(row["file"]), dtype=np.uint8)
                frame = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
                expected = (.5, .48) if "fort_focus" in row["observations"] else None
                self.assertEqual(s.Reader.centered_owned_tile(frame), expected)

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_owned_fort_card_binds_capacity_to_the_exact_name_coordinates_and_owner(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        folder = root / "shire-overnight-ef7dc69/fort-0618"
        reader = s.Reader(2)
        with ZipFile(folder / "fort-survey.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            row, = [row for row in manifest["frames"] if "fort_focus" in row["observations"]]
            raw = np.frombuffer(archive.read(row["file"]), dtype=np.uint8)
        frame = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
        offer = reader.owned_fort_controls(frame, "HOBBIT MEAT", "777slayer", (565, 938))
        self.assertEqual((offer["occupied_slots"], offer["capacity"]), (0, 2))
        self.assertAlmostEqual(offer["move"][0], s.pt(1021, 466)[0], delta=.01)
        self.assertIsNone(reader.owned_fort_controls(frame, "CHEF", "777slayer", (565, 938)))
        self.assertIsNone(reader.owned_fort_controls(frame, "HOBBIT MEAT", "Other", (565, 938)))
        self.assertIsNone(reader.owned_fort_controls(frame, "HOBBIT MEAT", "777slayer", (564, 938)))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_arrival_fort_card_uses_its_shifted_native_panel_not_absolute_coordinates(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        path = directory / "rta-overnight-0427/fort-qualification-readback/ruins-arrival-0842-frame-20.jpg"
        frame = s.cv2.imread(str(path))
        reader = s.Reader(2)
        controls = reader.owned_fort_controls(frame, "Ruins", "777slayer", (560, 889))
        self.assertIsNotNone(controls)
        self.assertEqual((controls["occupied_slots"], controls["capacity"]), (1, 5))
        self.assertIsNone(reader.owned_fort_controls(frame, "Ruins", "Unknown owner", (560, 889)))
        self.assertIsNone(reader.owned_fort_controls(frame, "Ruins", "777slayer", (560, 888)))
        self.assertIsNone(reader.owned_fort_controls(frame, "Other fort", "777slayer", (560, 889)))
        self.assertEqual(reader.focused_march_route(frame), {
            "commander": "Aragorn II, King of Men", "source": [566, 930], "destination": [560, 889],
        })

        from fort_live import NativeFortTransfer
        order = {"commander": "Aragorn II, King of Men", "origin": [566, 930], "destination": [560, 889]}
        bot = SimpleNamespace(r=reader, local_owner="777slayer", last_frame_at=TIME, binding=("fixture", "game", 0))
        driver = NativeFortTransfer(bot, None, s.pt)
        driver.arrival_names[(560, 889)] = "Ruins"
        proof, = driver.observations(frame, [order])
        self.assertEqual((proof.state, proof.commander, proof.destination), ("stationed", order["commander"], (560, 889)))
        self.assertEqual(list(driver.observations(frame, [{**order, "commander": "Balin"}])), [])
        self.assertEqual(list(driver.observations(frame, [{**order, "origin": [567, 930]}])), [])
        unlinked = frame.copy()
        height, width = unlinked.shape[:2]
        unlinked[round(height * 67 / 360):round(height * 85 / 360),
                 round(width * 483 / 640):round(width * 498 / 640)] = 0
        self.assertEqual(list(driver.observations(unlinked, [order])), [])

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_compact_fort_card_uses_the_fresh_owned_catalog_for_owner_identity(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        with ZipFile(directory / "shire-overnight-fbc2818/fort-hope-0638/fort-survey.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            row, = [row for row in manifest["frames"] if "fort_focus" in row["observations"]]
            raw = np.frombuffer(archive.read(row["file"]), dtype=np.uint8)
        frame = s.recognition_frame(s.cv2.imdecode(raw, s.cv2.IMREAD_COLOR), 1920)
        identity = "HOPE LAND", "777slayer", (1033, 1181)
        self.assertIsNone(reader.owned_fort_controls(frame, *identity))
        result = reader.owned_fort_controls(frame, *identity, catalog_owner_verified=True)
        self.assertEqual((result["occupied_slots"], result["capacity"]), (0, 3))
        self.assertIsNone(reader.owned_fort_controls(frame, "HOPE LAND", "777slayer", (1033, 1182),
                                                    catalog_owner_verified=True))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_move_chooser_binds_its_native_fort_name_and_coordinates(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        folder = directory / "shire-overnight-013e732/fort-no-passing-0650"
        reader = s.Reader(2)
        with ZipFile(folder / "fort-move-preview.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            rows = {next(iter(entry["observations"])): entry for entry in manifest["frames"]}
            frames = {entry["frame"]: s.recognition_frame(
                s.cv2.imdecode(np.frombuffer(archive.read(entry["file"]), np.uint8), s.cv2.IMREAD_COLOR), 1920)
                for entry in rows.values()}
        chooser = frames[rows["fort_move_arrival"]["frame"]]
        source = frames[rows["fort_focus"]["frame"]]
        expected = ("No passing", (1023, 1221))
        with patch.object(reader, "read", wraps=reader.read) as detected_text:
            self.assertFalse(reader.fort_move_destination(source, *expected))
            detected_text.assert_not_called()
            previous_calls = reader.ocr_calls
            self.assertFalse(reader.fort_move_destination(source.copy(), *expected))
            self.assertEqual(reader.ocr_calls, previous_calls)
            self.assertTrue(reader.fort_move_destination(chooser, *expected))
            detected_text.assert_called_once_with(chooser, 770, 245, 1145, 394)
        self.assertFalse(reader.fort_move_destination(chooser, "No passing", (1023, 1222)))
        self.assertFalse(reader.fort_move_destination(chooser, "Another Fort", (1023, 1221)))
        self.assertFalse(reader.shared_order_header(chooser))

        exact_line = reader.read_fixed_line
        with patch.object(reader, "read_fixed_line", side_effect=lambda frame, box, **settings:
                          None if box == s.MOVE_HEADING_BOX else exact_line(frame, box, **settings)):
            self.assertTrue(reader.fort_move_destination(chooser, *expected))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_selected_fort_move_has_a_distinct_native_travel_and_stamina_quote(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        with ZipFile(directory / "shire-overnight-233f0a4/fort-selected-0659/fort-move-preview.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            row, = [entry for entry in manifest["frames"] if "fort_move_commander" in entry["observations"]]
            image = s.cv2.imdecode(np.frombuffer(archive.read(row["file"]), np.uint8), s.cv2.IMREAD_COLOR)
        frame = s.recognition_frame(image, 1920)
        self.assertTrue(reader.fort_move_destination(frame, "No passing", (1023, 1221)))
        self.assertEqual(reader.order(frame), (True, 5135, 20))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_fort_move_final_control_requires_route_and_dedicated_icon(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)

        def frame(archive_path, filename):
            with ZipFile(directory / archive_path) as archive:
                return s.cv2.imdecode(np.frombuffer(archive.read(filename), np.uint8), s.cv2.IMREAD_COLOR)

        selected = frame("shire-overnight-233f0a4/fort-selected-0659/fort-move-preview.zip",
                         "frame-1798894661010060.png")
        chooser = frame("shire-overnight-013e732/fort-move-0650/fort-move-preview.zip",
                        "frame-1798894145972030.png")
        identity = ("No passing", (1023, 1221))
        for width in (960, 1920, 3840):
            with self.subTest(width=width):
                quote = reader.fort_move_quote(s.recognition_frame(selected, width), *identity)
                self.assertIsNotNone(quote)
                self.assertEqual((quote.seconds, quote.stamina_cost, quote.available_stamina), (5135, 20, 150))
        self.assertIsNone(reader.fort_move_quote(chooser, *identity))
        sweep = s.cv2.imread(str(directory / "shire-qualification-16-8f01e8d/early-preview-1798867612235011.jpg"))
        self.assertTrue(reader.shared_order_header(sweep))
        self.assertFalse(reader.fort_move_confirm_visible(sweep))
        self.assertIsNone(reader.fort_move_quote(sweep, *identity))
        self.assertIsNone(reader.fort_move_quote(selected, "Another fort", identity[1]))
        self.assertIsNone(reader.fort_move_quote(selected, identity[0], (501, 1013)))
        missing_route = selected.copy()
        missing_route[800:1088, 1120:2440] = (60, 100, 117)
        self.assertIsNone(reader.fort_move_quote(missing_route, *identity))
        blank_gold = selected.copy()
        blank_gold[1900:2080, 3500:3756] = (106, 162, 179)
        self.assertTrue(reader.order_button_is_gold(blank_gold))
        self.assertIsNone(reader.fort_move_quote(blank_gold, *identity))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_dim_fort_move_button_keeps_exact_control_route_and_identity(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        with ZipFile(directory / "rta-overnight-0427/0755-ruins-king-move-preview.zip") as archive:
            selected, map_view = [
                s.cv2.imdecode(np.frombuffer(archive.read(filename), np.uint8), s.cv2.IMREAD_COLOR)
                for filename in ("frame-1798897812502132.png", "frame-1798897812502129.png")
            ]
        identity = ("Ruins", (560, 889))
        for width in (960, 1920, 3840):
            with self.subTest(width=width):
                quote = reader.fort_move_quote(s.recognition_frame(selected, width), *identity)
                self.assertIsNotNone(quote)
                self.assertEqual((quote.seconds, quote.stamina_cost, quote.available_stamina), (250, 20, 150))
        self.assertIsNone(reader.fort_move_quote(map_view, *identity))
        self.assertIsNone(reader.fort_move_quote(selected, "Ruins", (560, 888)))
        blank_gold = selected.copy()
        blank_gold[1900:2080, 3500:3756] = (106, 162, 179)
        self.assertTrue(reader.order_button_is_gold(blank_gold))
        self.assertIsNone(reader.fort_move_quote(blank_gold, *identity))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_strategic_map_uses_its_own_verified_back(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(directory / "shire-overnight-450045a/first-native-transfer/world-atlas-recovery.zip") as archive:
            image = s.cv2.imdecode(np.frombuffer(archive.read("frame-1798900362520166.png"), np.uint8),
                                   s.cv2.IMREAD_COLOR)
        reader = s.Reader(2)
        for width in (960, 1920, 3840):
            with self.subTest(width=width):
                frame = s.recognition_frame(image, width)
                view = reader.navigation_view(frame, lambda: "other")
                self.assertEqual((view.screen, view.action), ("strategic map", "back"))
                self.assertAlmostEqual(view.point[0], .033, places=2)
        wrong_screen = image.copy()
        wrong_screen[1990:, :] = 0
        self.assertNotEqual(reader.navigation_view(wrong_screen, lambda: "other").screen, "strategic map")

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_fort_move_arrow_during_its_vertical_animation(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        with ZipFile(directory / "shire-overnight-667a014/move-0826/fort-move-preview.zip") as archive:
            selected = s.cv2.imdecode(np.frombuffer(archive.read("frame-1798899875942076.png"), np.uint8),
                                      s.cv2.IMREAD_COLOR)
        reader = s.Reader(2)
        identity = ("Ruins", (560, 889))
        for width in (960, 1920, 3840):
            with self.subTest(width=width):
                self.assertEqual(reader.fort_move_quote(s.recognition_frame(selected, width), *identity),
                                 s.FortMoveQuote(s.FORT_MOVE_CONFIRM, 250, 20, 150))
        self.assertIsNone(reader.fort_move_quote(selected, "Ruins", (560, 888)))
        blank_gold = selected.copy()
        blank_gold[1856:2112, 3500:3756] = (106, 162, 179)
        self.assertTrue(reader.order_button_is_gold(blank_gold))
        self.assertIsNone(reader.fort_move_quote(blank_gold, *identity))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_steep_fort_route_uses_tall_chevrons_with_an_exact_endpoint(self):
        directory = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        with ZipFile(directory / "rta-overnight-0427/0802-iron-isildur-move-preview.zip") as archive:
            selected = s.cv2.imdecode(np.frombuffer(archive.read("frame-1798898385963061.png"), np.uint8),
                                      s.cv2.IMREAD_COLOR)
        identity = ("300 lron", (501, 1013))
        for width in (960, 1920, 3840):
            with self.subTest(width=width):
                quote = reader.fort_move_quote(s.recognition_frame(selected, width), *identity)
                self.assertIsNotNone(quote)
                self.assertEqual((quote.seconds, quote.stamina_cost, quote.available_stamina), (1302, 20, 150))
        self.assertIsNone(reader.fort_move_quote(selected, "300 Iron", (500, 1013)))
        missing_route = selected.copy()
        missing_route[1060:1795, 2448:2516] = (60, 100, 117)
        self.assertIsNone(reader.fort_move_quote(missing_route, *identity))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_actual_fort_iron_spelling_requires_the_same_native_owner_and_coordinate(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"]).parent
        folder = root / "rta-integration-handoff/commander-roster/fort-staging"
        frame = s.recognition_frame(s.cv2.imread(str(folder / "native-1798893199397081.jpg")), 1920)
        reader = s.Reader(2)
        offer = reader.owned_fort_controls(frame, "300 lron", "777slayer", (501, 1013))
        self.assertEqual((offer["occupied_slots"], offer["capacity"]), (0, 2))
        self.assertIsNotNone(offer["move"])
        self.assertIsNone(reader.owned_fort_controls(frame, "300 Iron", "Other", (501, 1013)))
        self.assertIsNone(reader.owned_fort_controls(frame, "300 lron", "777slayer", (501, 1014)))
        self.assertIsNone(reader.owned_fort_controls(frame, "300 Irom", "777slayer", (501, 1013)))

    @unittest.skipUnless(os.getenv("RTW_FORT_ROUTE_FIXTURES"), "retained native fort route is not supplied")
    def test_retained_owned_fort_route_confirms_ownership_and_native_search_origin(self):
        directory = Path(os.environ["RTW_FORT_ROUTE_FIXTURES"])
        reader = s.Reader(2)

        def native_frame(bundle, row):
            encoded = bundle.read(row["file"])
            pixels = s.cv2.imdecode(np.frombuffer(encoded, dtype=np.uint8), s.cv2.IMREAD_COLOR)
            return s.recognition_frame(pixels, 1920)

        with ZipFile(directory / "fort-catalog.zip") as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            selected = next(row for row in manifest["frames"] if "fort_catalog" in row["observations"])
            catalog = reader.owned_fort_catalog(native_frame(bundle, selected), "777slayer", (566, 930))
            foreign_land = native_frame(bundle, manifest["frames"][0])
            self.assertIsNone(reader.owned_fort_catalog(foreign_land, "777slayer", (566, 930)))
        self.assertIsNotNone(catalog)
        self.assertEqual((catalog["count"], catalog["complete"]), (20, False))
        entries = [row for row in catalog["visible_forts"] if row["base"] == (565, 938)]
        self.assertEqual([(row["name"], row["access"]) for row in entries], [("HOBBIT MEAT", "owned")])

        with ZipFile(directory / "fort-survey.zip") as bundle:
            survey = json.loads(bundle.read("manifest.json"))
            arrived = next(row for row in survey["frames"] if "fort_search" in row["observations"])
            searched = native_frame(bundle, arrived)
            self.assertEqual(survey["run_id"], manifest["run_id"])
            self.assertEqual(survey["plan_revision"], manifest["plan_revision"])
            self.assertTrue(reader.mob_search_panel_ready(searched))
            self.assertEqual(reader.panel(searched), (45, (565, 938), None, None))

        self.assertEqual(len(survey["inputs"]), 4)
        self.assertTrue(all(row["operation"] == "tap" and row["result"] == "sent" and not row["mutation"]
                            for row in survey["inputs"]))
        focus_input = next(row for row in survey["inputs"] if row["frame"] == selected["frame"])
        np.testing.assert_allclose(focus_input["position"], entries[0]["point"], atol=.002, rtol=0)
        self.assertEqual(arrived["after_input"], survey["inputs"][-1]["input_id"])

    def test_native_recall_offer_has_a_guarded_map_exit(self):
        capture = os.environ.get("RTW_RECALL_OFFER_CAPTURE")
        if not capture:
            self.skipTest("set RTW_RECALL_OFFER_CAPTURE to the retained native offer")
        frame = s.recognition_frame(s.cv2.imread(capture), 1600)
        reader = s.Reader(inference_threads=2)
        navigation = reader.navigation_view(frame, "map")
        self.assertEqual((navigation.screen, navigation.action), ("recall speedup", "close native map panel"))
        self.assertEqual(navigation.point, (1217 / 1280, 91 / 720))
        self.assertIsNone(reader.overworld_modal_close(np.zeros_like(frame)))
        offer = reader.recall_owned_offer(frame)
        self.assertEqual((offer["item"], offer["count"], offer["seconds"], offer["remaining_seconds"]),
                         ("Recall Speed+ (5 minutes)", 9, 300, 159))
        self.assertIsNotNone(offer["point"])

    @unittest.skipUnless(os.getenv("RTW_SEARCH_CEILING_FIXTURES"), "saved search slider frames were not supplied")
    def test_saved_search_slider_separates_actual_ceiling_from_lower_level_and_unknown(self):
        root = Path(os.environ["RTW_SEARCH_CEILING_FIXTURES"])
        reader = s.Reader(2, shared_order_ocr=True)
        for name in ("frame-15.jpg", "frame-16.jpg", "frame-17.jpg"):
            with self.subTest(name=name):
                frame = s.cv2.imread(str(root / "rta-rtw2-0434-observer" / name))
                self.assertEqual(reader.panel(frame)[:2], (45, (566, 930)))
                self.assertTrue(reader.search_slider_at_ceiling(frame))
        lower = s.cv2.imread(str(root / "shire-limit-qualification-1-resume-2" / "outside-local-search.jpg"))
        self.assertEqual(reader.panel(lower)[0], 40)
        self.assertFalse(reader.search_slider_at_ceiling(lower))
        unknown = s.cv2.imread(str(root / "shire-qualification-7-60e9cdd" / "startup-opening-search.jpg"))
        self.assertFalse(reader.search_slider_at_ceiling(unknown))

    @unittest.skipUnless(os.getenv("RTW_NAVIGATION_ATLAS_FIXTURES"), "native navigation fixtures were not supplied")
    def test_native_atlas_reads_owned_map_search_army_city_and_draft_variants(self):
        root = Path(os.environ["RTW_NAVIGATION_ATLAS_FIXTURES"])
        reader = s.Reader(2)
        frames = {
            "shire-qualification-10-6127ece/startup-owned-map.jpg": "map",
            "shire-qualification-10-6127ece/startup-mobs-menu.jpg": "search menu",
            "shire-qualification-10-6127ece/startup-native-origin.jpg": "search",
            "shire-qualification-7-60e9cdd/startup-land.jpg": "map",
            "shire-qualification-5-280c146/army-unselected.jpg": "armies",
            "shire-qualification-5-280c146/army-dain-selected.jpg": "armies",
            "shire-full-roster-1/settlement-maintenance-entry.jpg": "settlement",
            "shire-full-roster-1/healing-selected-223-gauge.jpg": "apothecary",
            "shire-sweep-priority-2a22611/conscript-at-start.jpg": "conscript",
            "shire-sweep-priority-a05651d/training-refusal-exact.png": "conscript",
            "shire-integrated-fe360a0/training-exit-0156/conscript-exit-full.jpg": "conscript exit",
            "shire-fresh-completion-1/gandalf-white-return.jpg": "map",
        }
        for path, expected in frames.items():
            with self.subTest(path=path):
                image = s.cv2.imread(str(root / path))
                self.assertIsNotNone(image)
                scene = "search" if reader.mob_search_panel_ready(image) else reader.screen(image)
                self.assertEqual(reader.navigation_view(image, scene).screen, expected)

    def test_march_countdowns_discover_six_and_eight_observed_positions(self):
        reader = s.Reader.__new__(s.Reader)
        for positions in ((329, 408, 484, 559, 651, 763), (324, 381, 443, 508, 566, 628, 693, 771)):
            with self.subTest(positions=positions):
                tokens = [(f"00:00:{seconds:02}", 112, y) for seconds, y in enumerate(positions, 21)]
                tokens.extend([("00:00:48", 180, 530), ("00:00:39", 112, 796), ("00:00:00", 112, 741)])
                reader.read = lambda im, x0, y0, x1, y1: [
                    (text, x, y) for text, x, y in tokens if x0 <= x <= x1 and y0 <= y <= y1]
                self.assertEqual(reader.active_march_shortcuts(None, 60), list(reversed(positions)))
                self.assertEqual(reader.active_march_shortcuts(None, 23), list(reversed(positions[:3])))

    def test_march_countdowns_collapse_only_duplicate_labels_on_one_observed_row(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = Mock(return_value=[("00:00:21", 112, 681), ("00:00:21", 112, 684),
                                         ("00:00:31", 112, 763), ("00:00:37", 112, 766)])
        self.assertEqual(reader.march_shortcut_countdowns(None), [(682.5, 21)])

    @unittest.skipUnless(os.getenv("RTW_RAIL_STATUS_FIXTURES"), "saved native rail states were not supplied")
    def test_native_rail_marks_separate_marching_return_victory_and_next_round(self):
        root = Path(os.environ["RTW_RAIL_STATUS_FIXTURES"])
        reader = s.Reader(2)
        cases = {
            "shire-limit-qualification-1-resume-1/balin-outbound.jpg": [(94, "marching")],
            "shire-fresh-completion-1/gandalf-white-return.jpg": [(71, "returning_victory")],
            "shire-limit-qualification-1-resume-4/dain-return-observation.jpg": [(105, "returning_victory")],
            "shire-sweep-priority-f20138b/frame-11.jpg": [(80, "draw"), (243, "draw"), (53, "returning_victory")],
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                frame = s.cv2.imread(str(root / filename))
                self.assertIsNotNone(frame)
                self.assertEqual([(seconds, state) for _, seconds, state in reader.march_rail_activity(frame)], expected)

    def test_synthetic_red_shield_and_occlusion_stay_distinct(self):
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        frame[143:147, 28:32] = (45, 49, 212)
        self.assertEqual(s.Reader.march_shortcut_status(frame, 368), "returning_defeat")
        frame[143:147, 28:30] = (195, 220, 80)
        self.assertIsNone(s.Reader.march_shortcut_status(frame, 368))
        self.assertIsNone(s.Reader.march_shortcut_status(np.zeros((120, 200, 3), dtype=np.uint8), 368))

    def test_march_rail_shares_samples_and_never_falls_back_to_a_known_army(self):
        reader = s.Reader.__new__(s.Reader)
        reader.march_shortcut_countdowns = Mock(return_value=[(366, 120), (445, 69), (525, 58), (604, 49)])
        reader.march_shortcut_portrait = Mock(side_effect=lambda im, y: [round(y / 80) * 25] * 75)
        frame = object()
        portraits = {"Dáin Ironfoot": [125] * 75, "Gandalf the White": [150] * 75, "Balin": [175] * 75}
        self.assertEqual(reader.march_rail_matches(frame, portraits),
                         {"Dáin Ironfoot": (366, 120), "Gandalf the White": (445, 69), "Balin": (525, 58)})
        self.assertEqual(reader.unassigned_march_shortcuts(frame, 180, portraits.values()), [604])
        self.assertEqual(reader.march_shortcut_countdowns.call_count, 1)
        self.assertEqual(reader.march_shortcut_portrait.call_count, 12)
        self.assertEqual(reader.march_rail_matches(frame, {**portraits, "other": portraits["Balin"]}),
                         {"Dáin Ironfoot": (366, 120), "Gandalf the White": (445, 69)})
        reader.march_rail_matches(object(), portraits)
        self.assertEqual(reader.march_shortcut_countdowns.call_count, 2)

    def test_distinct_low_shortcuts_with_equal_timers_or_portraits_are_ambiguous(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = Mock(side_effect=lambda im, x0, y0, x1, y1: [
            ("00:00:29", 112, y) for y in (684, 763) if y0 <= y <= y1])
        portrait = [42] * 75
        reader.march_shortcut_portrait = Mock(return_value=portrait)
        self.assertIsNone(reader.outbound_shortcut_portrait(None, 29))
        self.assertIsNone(reader.matching_return_shortcut(None, portrait))

    @unittest.skipUnless(os.getenv("RTW_CENTERED_LAND_FIXTURE"), "saved centered land card was not supplied")
    def test_power_land_close_is_exact_on_retained_search_transition(self):
        frame = s.cv2.imread(os.environ["RTW_CENTERED_LAND_FIXTURE"])
        self.assertIsNotNone(frame)
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)
        coordinates, (x, y) = reader.centered_land_details(frame)
        transitioning = s.cv2.imread(str(Path(os.environ["RTW_CENTERED_LAND_FIXTURE"]).with_name("frame-01.jpg")))
        self.assertIsNotNone(transitioning)
        self.assertEqual(reader.centered_land_details(transitioning), (None, None))
        self.assertEqual(coordinates, (568, 930))
        self.assertAlmostEqual(x, 834, delta=4)
        self.assertAlmostEqual(y, 392, delta=4)

    @unittest.skipUnless(os.getenv("RTW_ARMY_EXIT_FIXTURES"), "saved army exit and search frames were not supplied")
    def test_live_back_transition_footer_disappears_only_on_settled_scene(self):
        root = Path(os.environ["RTW_ARMY_EXIT_FIXTURES"])
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)
        closing = s.cv2.imread(str(root / "shire-qualification-15-95357b5" / "frame-02.jpg"))
        settled = s.cv2.imread(str(root / "shire-qualification-15-95357b5" / "settled-read-only.jpg"))
        self.assertIsNotNone(closing)
        self.assertIsNotNone(settled)
        self.assertTrue(reader.army_order_footer_visible(closing))
        with patch.object(reader, "read", wraps=reader.read) as detected_text:
            self.assertTrue(reader.navigation_still_closing(closing, "armies"))
            self.assertFalse(reader.navigation_still_closing(settled, "armies"))
            self.assertFalse(reader.navigation_still_closing(closing, "reports"))
            detected_text.assert_not_called()
        self.assertEqual(reader.screen(closing), "other")
        self.assertFalse(reader.world_map_menu_visible(closing))
        self.assertFalse(reader.army_order_footer_visible(settled))
        self.assertTrue(reader.world_map_menu_visible(settled))
        self.assertEqual(reader.screen(settled), "map")
        self.assertEqual(reader.map_selection(settled), ("neutral", None))

    def test_centered_settlement_owner_requires_one_exact_visible_label(self):
        reader = object.__new__(s.Reader)
        reader.read = Mock(return_value=[("MyTown", 800, 198)])
        self.assertTrue(reader.centered_settlement_owner(None, "mytown"))
        self.assertFalse(reader.centered_settlement_owner(None, "town"))
        reader.read.return_value.append(("MyTown", 790, 210))
        self.assertFalse(reader.centered_settlement_owner(None, "mytown"))

    @unittest.skipUnless(os.getenv("RTW_SHIRE_SWEEP_FIXTURES"), "saved Shire sweep frames were not supplied")
    def test_saved_shire_search_and_both_faded_order_quotes(self):
        root = Path(os.environ["RTW_SHIRE_SWEEP_FIXTURES"])
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)

        def frame(name):
            image = s.cv2.imread(str(root / name))
            self.assertIsNotNone(image)
            return image

        first = frame("observed-1798861589545003.jpg")
        second = frame("observed-1798861589545017.jpg")
        self.assertEqual(reader.panel(first), (40, (570, 933), 1, 4))
        self.assertEqual(reader.panel(second), (40, (570, 933), 2, 4))
        for frame_id, point, seconds in ((1798861589545008, [571, 934], 194),
                                         (1798861589545021, [576, 939], 409)):
            with self.subTest(target=point):
                actual = frame(f"early-preview-{frame_id}.jpg")
                self.assertTrue(reader.army_screen(actual))
                self.assertEqual(reader.sweep_target(actual), (40, point))
                self.assertEqual(reader.order(actual), (True, seconds, 10))
                self.assertEqual(reader.target_power(actual), 51810)
                self.assertEqual(reader.encounter_difficulty(actual), "evenly matched")
                self.assertEqual(reader.fast_order_preview(actual),
                                 {"target": (40, point), "cost": 10, "stamina": 150, "seconds": seconds,
                                  "power": 51810, "difficulty": "evenly matched"})
                before = reader.ocr_calls
                self.assertEqual(reader.encounter_difficulty(actual), "evenly matched")
                self.assertEqual(reader.ocr_calls, before)
        drift = frame("observed-1798861589545026.jpg")
        self.assertEqual(reader.panel(drift), (40, (575, 938), None, None))
        self.assertIsNone(reader.encounter_difficulty(drift))
        self.assertIsNone(reader.encounter_difficulty(frame("observed-1798861589545007.jpg")))

    def test_faded_banner_requires_exact_confident_phrase_on_a_full_size_frame(self):
        reader = object.__new__(s.Reader)
        reader.frame, reader.crops = None, {}
        reader.ocr_seconds = reader.ocr_calls = 0
        image = np.zeros((1080, 1920, 3), dtype=np.uint8)
        cases = (
            ("Evenly matched", .94, "evenly matched"),
            ("Evenly matched", .83, None),
            ("Not Evenly matched", .99, None),
            ("Evenly natched", .99, None),
            ("Hard", .99, None),
        )
        for text, confidence, expected in cases:
            with self.subTest(text=text, confidence=confidence):
                reader.ocr = Mock(return_value=SimpleNamespace(txts=(text,), scores=(confidence,)))
                fresh = image.copy()
                self.assertEqual(reader.faded_order_banner(fresh), expected)
                self.assertEqual(reader.faded_order_banner(fresh), expected)
                reader.ocr.assert_called_once()
        reader.ocr.reset_mock()
        self.assertIsNone(reader.faded_order_banner(image[::3, ::3].copy()))
        reader.ocr.assert_not_called()

    @unittest.skipUnless(os.getenv("RTW_HOME_PREFLIGHT_FIXTURES"), "saved home preflight frames were not supplied")
    def test_saved_preflight_land_remains_the_same_nonsettlement(self):
        root = Path(os.environ["RTW_HOME_PREFLIGHT_FIXTURES"])
        reader = s.Reader(inference_threads=4, shared_order_ocr=True)
        for name in ("preflight-before.jpg", "preflight-after-tap.jpg", "preflight-timeout.jpg"):
            with self.subTest(frame=name):
                frame = s.cv2.imread(str(root / name))
                self.assertIsNotNone(frame)
                self.assertEqual(reader.screen(frame), "map")
                self.assertEqual(reader.map_selection(frame), ("land", (570, 933)))
                self.assertFalse(reader.castle_icon(frame))

    def test_map_selection_uses_distinct_actions_and_exact_coordinates(self):
        reader = object.__new__(s.Reader)
        detail = [("(566,930)", 410, 560)]
        actions = [("Enter", 1000, 380), ("Summon", 1000, 475)]
        reader.read = lambda im, *box: actions if box[0] == 815 else detail
        self.assertEqual(reader.map_selection(None), ("settlement", (566, 930)))
        actions[:] = [("Enter", 1000, 380)]
        self.assertEqual(reader.map_selection(None), ("unresolved", None))
        actions[:] = [("March", 1000, 380)]
        self.assertEqual(reader.map_selection(None), ("unresolved", None))
        detail.append(("1 Power Land", 410, 250))
        self.assertEqual(reader.map_selection(None), ("land", (566, 930)))
        detail.append(("(570,933)", 410, 560))
        self.assertEqual(reader.map_selection(None), ("unresolved", None))
        actions[:] = [("Sweep", 1100, 420)]
        reader.card = lambda frame: MOB
        self.assertEqual(reader.map_selection(None), ("mob", MOB[1]))
        actions.clear()
        self.assertEqual(reader.map_selection(None), ("neutral", None))

    @unittest.skipUnless(os.getenv("RTW_SWEEP_PREVIEW_FIXTURES"), "saved sweep preview frames were not supplied")
    def test_retained_fading_preview_and_exit_frames(self):
        root = Path(os.environ["RTW_SWEEP_PREVIEW_FIXTURES"])
        selected = s.cv2.imread(str(root / "army-dain-selected.jpg"))
        exit_frame = s.cv2.imread(str(root / "army-safe-exit.jpg"))
        self.assertIsNotNone(selected)
        self.assertIsNotNone(exit_frame)
        reader = s.Reader(inference_threads=4, shared_order_ocr=True)
        self.assertTrue(reader.army_screen(selected))
        self.assertEqual(reader.sweep_target(selected), (40, [571, 934]))
        names = [s.normalized(row["name"]) for row in reader.armies(selected) if s.Sweeper.highlighted(selected, row["y"])]
        self.assertEqual(names, ["dain ironfoot"])
        self.assertEqual(reader.order(selected), (True, 194, 10))
        self.assertEqual(reader.target_power(selected), 51810)
        self.assertIsNone(reader.encounter_difficulty(selected))
        self.assertIsNone(reader.sweep_target(exit_frame))

    @unittest.skipUnless(os.getenv("RTW_MERGED_LEVEL_FIXTURE"), "saved merged-level frame was not supplied")
    def test_saved_merged_level_keeps_difficulty_unknown(self):
        frame = s.cv2.imread(os.environ["RTW_MERGED_LEVEL_FIXTURE"])
        self.assertIsNotNone(frame)
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)
        self.assertEqual(reader.sweep_target(frame), (40, [571, 934]))
        self.assertEqual(reader.target_power(frame), 51810)
        self.assertEqual(reader.order(frame), (True, 194, 10))
        self.assertIsNone(reader.encounter_difficulty(frame))
        self.assertEqual(reader.fast_order_preview(frame),
                         {"target": (40, [571, 934]), "cost": 10, "stamina": 150, "seconds": 194,
                          "power": 51810, "difficulty": None})

    def test_outfit_reserves_require_anchored_exact_counts_and_stay_partial(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = {(1000, 12, 1455, 70): [("40 Balin", 1069, 55)],
                  (1000, 120, 1150, 173): [("24/30", 1076, 146)],
                  (95, 635, 1270, 804): [("Positioned", 200, 667), ("Militia", 200, 751), ("Herald", 412, 751),
                                         ("Knight", 620, 751), ("1,302", 200, 783), ("1.3m", 412, 783), ("0", 620, 783)]}
        reader.read = lambda im, *box: tokens[box]
        result = reader.outfit_reserve_status(None)
        self.assertEqual(result["visible_reserves"], {"Militia": 1302, "Herald": None, "Knight": 0})
        self.assertEqual(result["positioned_labels"], ["Militia"])
        self.assertFalse(result["complete_roster"])
        tokens[(1000, 120, 1150, 173)].clear()
        self.assertIsNone(reader.outfit_reserve_status(None))

    def test_device_reuses_its_first_usable_capture(self):
        from emulator import Device
        device = Device.__new__(Device)
        device.capture_id = None
        device.display = 0
        captured = np.tile(np.arange(60, dtype=np.uint8).reshape(10, 2, 3), (1, 2, 1))
        with patch.object(device, "grab", return_value=captured) as grab:
            self.assertIs(device.shot(), captured)
            grab.assert_called_once_with(None)

    def test_defender_power_uses_the_exact_defender_row_from_the_shared_footer(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = [("¥51,810", 660, 711), ("Lv.40 1/1", 810, 711), ("X63,520", 660, 774)]
        reader.read = lambda im, *box: tokens if box == (470, 500, 1438, 805) else []
        self.assertEqual(reader.target_power(None), 51810)
        tokens[0] = ("×51,810 Lv.40 1/1", 710, 715)
        self.assertEqual(reader.target_power(None), 51810)
        for malformed in ("0", "unknown", "51,810 Lv.40 1/1 52,000", "51,810 61,772", "Lv.40 1/1"):
            tokens[0] = (malformed, 660, 711)
            self.assertIsNone(reader.target_power(None))
        tokens[:1] = [("X51,810", 620, 711), ("X52,000", 680, 711)]
        self.assertIsNone(reader.target_power(None))

    def test_defender_power_accepts_only_an_exact_merged_defender_line(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = []
        reader.order_text = lambda frame: tokens
        for label, x, y, expected in (
            ("×51,810 Lv.40 1/1", 710, 715, 51810),
            ("￥51,810 Lv.40 1/1", 710, 715, 51810),
            ("×51,810 Lv.40 1/1 damaged", 710, 715, None),
            ("×51,810 Lv.401/1", 710, 715, 51810),
            ("×51,810 Lv.411/11", 710, 715, None),
            ("×51,810 Lv.40 1/1", 710, 778, None),
            ("×51,810 Lv.40 1/1", 810, 715, None),
        ):
            with self.subTest(label=label, x=x, y=y):
                tokens[:] = [(label, x, y)]
                self.assertEqual(reader.target_power(None), expected)
        tokens[:] = [("×51,810 Lv.40 1/1", 710, 715), ("X51,811", 625, 715)]
        self.assertIsNone(reader.target_power(None))

    def test_combat_level_uses_one_unambiguous_defender_label_on_the_current_frame(self):
        reader = s.Reader.__new__(s.Reader)
        reader.shared_order_ocr = True
        reader.shared_order_header = Mock(return_value=True)
        reader.sweep_location = Mock(return_value=(571, 934))
        reader.order_text = Mock()
        for token, expected in (
            ("Lv.401/1", 40),
            ("Lv.401 / 1", 40),
            ("Lv.40 1/1", 40),
            ("Lv.40", 40),
            ("Lv.411/11", None),
            ("Lv.402/1", None),
            ("Lv.400/1", None),
            ("Lv.990/0", None),
            ("Lv.401/1 Lv.11", None),
            ("401/1", None),
        ):
            with self.subTest(token=token):
                reader.order_text.return_value = [(token, 811, 722), ("Lv.11", 810, 769)]
                target = (expected, [571, 934]) if expected is not None else None
                self.assertEqual(reader.sweep_target(None), target)
        reader.order_text.return_value = [("×51,810 Lv.401/1", 710, 722)]
        self.assertEqual(reader.sweep_target(None), (40, [571, 934]))
        reader.order_text.return_value.append(("Lv.41", 810, 722))
        self.assertIsNone(reader.sweep_target(None))
        reader.order_text.return_value[-1] = ("Lv.411/11", 810, 722)
        self.assertIsNone(reader.sweep_target(None))

    def test_chart_uses_only_matching_aligned_single_digit_casualties(self):
        reader = s.Reader.__new__(s.Reader)
        reader.battle_chart = lambda frame: True
        reader.read = lambda frame, *box: {
            (443, 312, 790, 358): [("42Gandalf the White", 580, 338)],
            (1030, 312, 1250, 363): [("40", 1052, 338)],
            (410, 520, 820, 603): [("Wounded", 485, 546), ("Dead", 463, 582), ("3", 773, 582)],
        }[box]
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        attempts = []
        reader.chart_cell = lambda _, y: attempts.append(y) or 1
        summary = {"commander": "Gandalf the White", "level": 40}
        self.assertEqual(reader.battle_chart_losses(frame, summary),
                         {"wounded": 1, "dead": 3, "removed_from_army": 4})
        self.assertIsNone(reader.battle_chart_losses(frame, {**summary, "level": 41}))
        self.assertEqual(attempts, [546])

    def test_chart_contrast_fallback_still_requires_two_matching_amounts(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        for second, expected in (("0", 0), ("9", None)):
            with self.subTest(second=second):
                reader = s.Reader.__new__(s.Reader)
                reader.ocr_seconds = 0
                reader.ocr_calls = 0
                observations = iter([("0", .97), ("0", .999), ("0", .94), (second, .999)])

                def recognize(image, **options):
                    amount, confidence = next(observations)
                    return SimpleNamespace(txts=[amount], scores=[confidence])

                reader.ocr = recognize
                self.assertEqual(reader.chart_cell(frame, 546), expected)
                self.assertEqual(reader.ocr_calls, 4)

    def test_receipt_parser_replays_observed_report_layout(self):
        reader = s.Reader.__new__(s.Reader)
        boxes = {
            (915, 23, 1438, 97): [("2030/02/02 03:04:05 (UTC)", 1120, 72), ("(120,340)", 1350, 72)],
            (532, 341, 853, 388): [("Isildur", 668, 359)],
            (1070, 341, 1220, 396): [("40 Brigand", 1170, 369)],
        }
        reader.read = lambda im, *box: boxes[box]
        result = reader.battle_detail("simulated report")
        self.assertEqual(result["coordinates"], [120, 340])
        self.assertEqual(result["commander"], "Isildur")
        self.assertEqual(result["level"], 40)

    def test_ocr_cache_reuses_only_the_same_frame_and_crop(self):
        reader = s.Reader.__new__(s.Reader)
        reader.frame, reader.crops = None, {}
        calls = []
        reader._recognize = lambda frame, *box, scene=False: calls.append((frame, box, scene)) or [("map", 300, 500)]
        first, second = object(), object()
        reader.read(first)
        reader.read(first)
        reader.read(first, 100, 100, 500, 500)
        reader.read(second)
        self.assertEqual(len(calls), 3)

    def test_scene_fast_path_preserves_search_detection_and_defers_army_to_full_ocr(self):
        reader = s.Reader.__new__(s.Reader)
        reader.scene_ocr = object()
        reader.read_fixed_line = Mock(return_value=None)
        top, menu, panel = (100, 25, 1100, 95), (850, 790, 1300, 819), (310, 210, 625, 345)
        tokens = {(top, True): "", (menu, True): "Items Commander Mathom", (panel, False): "wandering"}
        reader.read = lambda im, *box, scene=False: [(tokens[box, scene], 0, 0)]
        self.assertEqual(reader.screen(None), "search")
        tokens[top, True] = "Choose Army"
        tokens[top, False] = "Choose Army"
        self.assertEqual(reader.screen(None), "armies")
        tokens[top, True], tokens[menu, True], tokens[top, False], tokens[menu, False] = "", "Items", "", ""
        self.assertEqual(reader.screen(None), "other")

    def test_fixed_heading_rejects_unrelated_scenes_before_mob_panel_ocr(self):
        reader = object.__new__(s.Reader)
        reader.read_fixed_line = Mock(side_effect=("Apothecary", "Notification", "Choose Army", "Unknown"))
        reader.mob_search_panel_ready = Mock(return_value=True)
        bot = SimpleNamespace(r=reader)
        self.assertEqual(s.Sweeper.search_scene(bot, None), "other")
        self.assertEqual(s.Sweeper.search_scene(bot, None), "reports")
        self.assertEqual(s.Sweeper.search_scene(bot, None), "armies")
        reader.mob_search_panel_ready.assert_not_called()
        self.assertEqual(s.Sweeper.search_scene(bot, None), "search")

    def test_exact_notification_header_bypasses_detection_and_unknown_header_falls_back(self):
        reader = object.__new__(s.Reader)
        reader.scene_ocr = object()
        reader.read_fixed_line = Mock(side_effect=("Notification", None))
        reader._read = Mock(return_value=[])
        self.assertTrue(reader.notification_visible(None))
        reader._read.assert_not_called()
        self.assertFalse(reader.notification_visible(None))
        reader._read.assert_called_once()

    def test_pixel_exact_crop_cache_rejects_changes_and_respects_invalidation(self):
        reader = s.Reader.__new__(s.Reader)
        reader.frame, reader.crops, reader.previous_crops = None, {}, OrderedDict()
        reader.ocr_cache_hits = reader.ocr_calls = reader.ocr_seconds = 0
        reader.ocr = lambda *_args, **_kwargs: SimpleNamespace(txts=[])
        base = np.zeros((796, 1420, 3), dtype=np.uint8)
        outside = base.copy()
        outside[-1, -1] = 255
        inside = base.copy()
        inside[30, 30] = 255
        box = (18, 23, 340, 195)
        reader.read(base, *box)
        reader.read(outside, *box)
        self.assertEqual((reader.ocr_calls, reader.ocr_cache_hits), (1, 1))
        reader.read(inside, *box)
        self.assertEqual((reader.ocr_calls, reader.ocr_cache_hits), (2, 1))
        reader.invalidate_frame()
        reader.read(base.copy(), *box)
        self.assertEqual((reader.ocr_calls, reader.ocr_cache_hits), (2, 2))
        reader.invalidate()
        reader.read(inside, *box)
        self.assertEqual((reader.ocr_calls, reader.ocr_cache_hits), (3, 2))

    def test_fixed_label_reuses_only_an_identical_crop_and_recognition_settings(self):
        reader = s.Reader.__new__(s.Reader)
        reader.frame, reader.crops, reader.previous_crops = None, {}, OrderedDict()
        reader.ocr_calls = reader.ocr_seconds = reader.ocr_cache_hits = 0
        reader.ocr = Mock(side_effect=[SimpleNamespace(txts=[label], scores=[.99])
                                       for label in ("Choose Army", "Notification", "Barracks")])
        first = np.zeros((796, 1420, 3), dtype=np.uint8)
        outside_change = first.copy()
        outside_change[-1, -1] = 255
        inside_change = first.copy()
        inside_change[20, 100] = 255
        box = (110, 26, 365, 82)
        self.assertEqual(reader.read_fixed_line(first, box), "Choose Army")
        reader.invalidate_frame()
        self.assertEqual(reader.read_fixed_line(outside_change, box), "Choose Army")
        self.assertEqual(reader.read_fixed_line(inside_change, box), "Notification")
        self.assertEqual(reader.read_fixed_line(inside_change, box, scale=2), "Barracks")
        self.assertEqual((reader.ocr_calls, reader.ocr_cache_hits), (3, 1))

    def test_treatment_rows_pair_selected_with_exact_labels_and_leave_truncation_unreadable(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = lambda im, *box: [("Treat wounded soldiers 0/1,322", 997, 360), ("II Guard of...", 655, 405),
                                       ("Treat wounded soldiers 25/700", 998, 472), ("III Herald", 646, 518),
                                       ("III", 646, 519), ("Treat wounded soldiers 901/700", 996, 535), ("II Militia", 649, 580)]
        self.assertEqual(reader.treatment_rows(None), {"Herald": {"selected": 25, "wounded": 700}})

    def test_queue_counters_fail_closed_on_hourglass_prefix_or_missing_count(self):
        self.assertEqual(s.Reader.panel_capacity([("0/4", 0, 0)], limit=20), {"used": 0, "capacity": 4})
        self.assertIsNone(s.Reader.panel_capacity([("80/4", 0, 0)], limit=20))
        self.assertIsNone(s.Reader.panel_capacity([], limit=20))
        self.assertEqual(s.Reader.panel_capacity([("137.5/200", 0, 0)], decimal=True), {"used": 137.5, "capacity": 200})

    def test_tight_banner_detector_keeps_unsupported_labels_as_conflicts(self):
        reader = s.Reader.__new__(s.Reader)
        reader.shared_order_ocr = True
        reader.scene_ocr = object()
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        reader.order_text = lambda _: []
        reader.faded_order_banner = Mock(return_value="evenly matched")
        reader._read = Mock(side_effect=[[("distant label", 900, 575)], [("Contradictory quote", 960, 532)]])
        self.assertEqual(reader.difficulty_evidence(frame), (None, True))
        reader.faded_order_banner.assert_not_called()
        self.assertEqual(reader._read.call_args_list[-1].kwargs, {"scene": True})

    @unittest.skipUnless(os.getenv("RTW_Q16_ORDER_FIXTURE"), "saved Q16 order frame was not supplied")
    def test_saved_q16_order_keeps_exact_fields_and_banner_parity(self):
        im = s.recognition_frame(s.cv2.imread(os.environ["RTW_Q16_ORDER_FIXTURE"]), 1920)
        reader = s.Reader(inference_threads=2, shared_order_ocr=True)
        actual = reader.difficulty_evidence(im)
        reader.invalidate()
        with patch.object(reader, "order_banner_tokens", lambda frame: reader.read(frame, 690, 473, 1185, 542)):
            self.assertEqual(reader.difficulty_evidence(im), actual)
        self.assertEqual(reader.sweep_target(im), (40, [571, 934]))
        self.assertEqual(reader.order(im), (True, 194, 10))
        self.assertEqual(reader.target_power(im), 51810)
        selected = [row for row in reader.armies(im) if s.Sweeper.highlighted(im, row["y"])]
        self.assertEqual([(row["name"], row["stamina"], row["power"]) for row in selected],
                         [("Dáin Ironfoot", 150, 61772)])

    def test_fast_battle_detail_matches_legacy_and_falls_back_when_actor_is_not_bound(self):
        reader = s.Reader.__new__(s.Reader)
        reader.scene_ocr = object()
        header = (915, 23, 1438, 97)
        actors = (532, 341, 1220, 396)
        attacker = (532, 341, 853, 388)
        defender = (1070, 341, 1220, 396)
        available = {
            header: [("2027/01/01 23:50:07(UTC)(1049,1207)", 1181, 74)],
            actors: [("42Gandalf the White", 660, 358), ("40", 1114, 364), ("Brig", 1198, 363)],
            attacker: [("42Gandalf the White", 660, 358)],
            defender: [("40", 1114, 364)],
        }
        reads = []

        def read(frame, *box, scene=False):
            reads.append((box, scene))
            return available[box]

        reader.read = read
        legacy = reader.battle_detail(None)
        self.assertEqual(legacy["commander"], "Gandalf the White")
        self.assertEqual(legacy["level"], 40)
        reader.fast_report_ocr = True
        reads.clear()
        self.assertEqual(reader.battle_detail(None), legacy)
        self.assertEqual(reads, [(header, True), (actors, True)])
        reads.clear()
        available[actors][0] = ("42Gandalf the White", 980, 358)
        self.assertEqual(reader.battle_detail(None), legacy)
        self.assertEqual(reads[-3:], [(header, False), (attacker, False), (defender, False)])
        available[attacker] = []
        self.assertIsNone(reader.battle_detail(None))

    @unittest.skipUnless(os.getenv("RTW_Q16_REPORT_FIXTURES"), "saved Q16 map and report frames were not supplied")
    def test_q16_badge_and_battle_detail_match_retained_frames(self):
        root = Path(os.environ["RTW_Q16_REPORT_FIXTURES"])
        reader = s.Reader(inference_threads=2)
        for index, expected in ((4, 6), (10, 6), (14, None), (15, 7), (16, 7), (17, None), (19, None)):
            with self.subTest(frame=index):
                image = s.cv2.imread(str(root / f"frame-{index:02}.jpg"))
                self.assertIsNotNone(image)
                self.assertEqual(reader.report_badge(image), expected)
                self.assertEqual(reader.notification_visible(image), index == 17)
        for index in (17, 18):
            image = s.cv2.imread(str(root / f"frame-{index:02}.jpg"))
            self.assertTrue(reader.notification_visible(image))
            reader.fast_report_ocr = False
            legacy = reader.battle_detail(image)
            reader.invalidate()
            reader.fast_report_ocr = True
            self.assertEqual(reader.battle_detail(image), legacy)
            self.assertEqual(legacy, {"reported_at": 1798867693, "coordinates": [571, 934],
                                      "commander": "Dáin Ironfoot", "level": 40})

    def test_battle_chart_requires_matching_actors_and_separates_losses(self):
        r = s.Reader.__new__(s.Reader)
        r.battle_chart = lambda im: True
        tokens = {
            (443, 312, 790, 358): [("44 Isildur", 594, 337)],
            (1030, 312, 1250, 363): [("35 Brigand", 1067, 338)],
            (410, 520, 820, 603): [("Wounded", 485, 545), ("37", 765, 545), ("Dead", 464, 582), ("19", 765, 582)],
        }
        r.read = lambda frame, *box: tokens[box]
        summary = {"commander": "Isildur", "level": 35}
        self.assertEqual(r.battle_chart_losses(None, summary), {"wounded": 37, "dead": 19, "removed_from_army": 56})
        self.assertIsNone(r.battle_chart_losses(None, {**summary, "commander": "Balin"}))
        self.assertIsNone(r.battle_chart_losses(None, {**summary, "level": 34}))
        tokens[(410, 520, 820, 603)].pop()
        self.assertIsNone(r.battle_chart_losses(None, summary))

    def test_reward_signature_requires_color_and_shape(self):
        self.assertEqual(s.Reader.reward_signature(0xF6F7F9F0F0F0E064, 10, 15), "stone")
        self.assertEqual(s.Reader.reward_signature(0xF6F6E4A4A5AAAECC, 22, 7), "grain")
        self.assertEqual(s.Reader.reward_signature(0xF7FBF9F9F9F3E3E3, 38, 71), "gems")
        self.assertIsNone(s.Reader.reward_signature(0xF7FBF9F9F9F3E3E3, 22, 7))
        self.assertIsNone(s.Reader.reward_signature(0, 38, 71))

    def test_report_grain_fragment_never_becomes_verified_zero(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = Mock(return_value=[("Reward", 539, 517), ("15000", 916, 610), ("000", 1048, 611)])
        reader.read_fixed_line = Mock(return_value="5.000")
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        with patch.object(s.Reader, "reward_signature", side_effect=[None, None, None, "stone", "grain", None, None]):
            rewards, _ = reader.battle_evidence(frame)
        self.assertEqual(rewards, {"stone": 15000})

    def test_report_keeps_conflicting_gem_amounts_unknown(self):
        reader = s.Reader.__new__(s.Reader)
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        for label, expected in (("Gems 0", {}), ("Gems 80", {"gems": 80}), ("Gems 000", {"gems": 80})):
            with self.subTest(label=label):
                reader.read = Mock(return_value=[("Reward", 539, 517), (label, 800, 517), ("80", 788, 610)])
                with patch.object(s.Reader, "reward_signature", side_effect=[None, None, "gems", None, None, None, None]):
                    rewards, _ = reader.battle_evidence(frame)
                self.assertEqual(rewards, expected)

    def test_report_accepts_only_complete_amounts_for_named_rewards(self):
        reader = s.Reader.__new__(s.Reader)
        for amount, expected in (("0", {"gems": 0}), ("80", {"gems": 80}), ("15,000", {"gems": 15000}),
                                 ("000", {}), ("0,000", {}), ("015,000", {}), ("1234,567", {})):
            with self.subTest(amount=amount):
                reader.read = Mock(return_value=[(f"Gems {amount}", 800, 517)])
                self.assertEqual(reader.battle_evidence(None)[0], expected)
        reader.read = Mock(return_value=[("Mathom Medal 2", 700, 517), ("Mathom Coin 1", 800, 517)])
        self.assertEqual(reader.battle_evidence(None)[0], {"mathom_coins": 1})
        reader.read = Mock(return_value=[("Mathom Coin 1", 700, 517), ("Mathom Coins 1", 800, 517)])
        self.assertEqual(reader.battle_evidence(None)[0], {"mathom_coins": 1})
        reader.read.return_value.append(("Mathom Coin 2", 900, 517))
        self.assertEqual(reader.battle_evidence(None)[0], {})

    def test_saved_resource_signatures_stay_distinct_from_gems_and_items(self):
        for signature, green_blue, green_red, expected in (
            (0xF3B773F8818EB086, 21.42, 7.64, "wood"),
            (0xF6D7E3E3C6CC8C8D, 4.35, 16.79, "ore"),
            (0xF7F7F1D0F4F4F0E8, 45.94, -8.46, "gold"),
            (0xF7F7F1D0F4F4F0E8, 45.94, 65, None),
            (0x8DE88BF2F0501919, 2.68, 18.24, None),
        ):
            with self.subTest(signature=signature):
                self.assertEqual(s.Reader.reward_signature(signature, green_blue, green_red), expected)

    def test_tile_fallback_requires_a_positive_complete_amount_and_no_duplicate_icon(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = Mock(return_value=[("Reward", 539, 517), ("000", 1170, 611)])
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        for candidate, expected in (("1,000", {"gold": 1000}), ("0", {}), ("1.000", {})):
            with self.subTest(candidate=candidate):
                reader.read_fixed_line = Mock(return_value=candidate)
                with patch.object(s.Reader, "reward_signature", side_effect=[None, None, None, None, None, "gold", None]):
                    self.assertEqual(reader.battle_evidence(frame)[0], expected)
        reader.read = Mock(return_value=[("Reward", 539, 517), ("1000", 1156, 611), ("1200", 1279, 611),
                                         ("Gold 1000", 800, 517)])
        with patch.object(s.Reader, "reward_signature", side_effect=[None, None, None, None, None, "gold", "gold"]):
            self.assertEqual(reader.battle_evidence(frame)[0], {})

    def test_medal_is_a_labelled_item_observation_separate_from_reward_currencies(self):
        reader = s.Reader.__new__(s.Reader)
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.assertEqual(reader.reward_signature(0xF0FC7AF9D9A1E9D1, -8.86, 8.07), "mathom_medal")
        self.assertIsNone(reader.reward_signature(0xF0FC7AF9D9A1E9D1, 38, 71))
        reader.reward_icons = Mock(return_value=[(3, 788, "mathom_medal")])
        reader.read = Mock(return_value=[("[Mathom Medal]", 627, 147)])
        self.assertEqual(reader.open_reward_item_tooltip(frame), {"type": "mathom_medal", "tile": 3, "amount": None})
        for invalid in ([("Mathom Coin", 627, 147)], [("Mathom Medal 1", 627, 147)],
                        [("Mathom Medal", 627, 147), ("Mathom Medal", 831, 152)]):
            with self.subTest(invalid=invalid):
                reader.read.return_value = invalid
                self.assertIsNone(reader.open_reward_item_tooltip(frame))
        reader.read.return_value = [("Mathom Medal", 627, 147)]
        reader.reward_icons.return_value = [(3, 788, "mathom_medal"), (4, 911, "mathom_medal")]
        self.assertIsNone(reader.open_reward_item_tooltip(frame))
        reader.reward_icons.return_value = [(3, 788, "mathom_medal")]
        reader.read.return_value = [("Reward", 260, 516), ("1", 788, 613), ("Mathom Coin 2", 550, 520),
                                    ("Ring EXP 200", 700, 520)]
        self.assertEqual(reader.battle_evidence(frame)[0], {"mathom_coins": 2, "ring_xp": 200})

    def test_thumbnail_tile_needs_a_full_crop_for_plausible_but_clipped_amounts(self):
        reader = s.Reader.__new__(s.Reader)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        reader.read = Mock(return_value=[("Reward", 260, 516), ("950", 805, 609), ("103950", 915, 611)])
        reader.read_fixed_line = Mock(return_value=None)
        with patch.object(s.Reader, "reward_signature", side_effect=[None, None, "wood", "stone", None, None, None]):
            self.assertEqual(reader.battle_evidence(frame)[0], {})
        reader.read.return_value[-1] = ("15000", 915, 611)
        reader.read_fixed_line = Mock(side_effect=[None, "15,000"])
        with patch.object(s.Reader, "reward_signature", side_effect=[None, None, "wood", "stone", None, None, None]):
            self.assertEqual(reader.battle_evidence(frame)[0], {"stone": 15000})

    def test_verified_xp_icons_distinguish_commander_and_fellowship(self):
        self.assertEqual(s.Reader.reward_signature(0x426B67C8C8E8E4AD, 31, -4.2), "commander_xp")
        self.assertEqual(s.Reader.reward_signature(0xE46967C8C8E8E4AD, 31, -4.3), "commander_xp")
        self.assertEqual(s.Reader.reward_signature(0xD435F542D0D850D1, 32.2, -7.3), "fellowship_xp")
        self.assertIsNone(s.Reader.reward_signature(0xD435F542D0D850D1, 38, 71))

    def test_loopback_capture_matches_raw_decoder_with_fragmented_reads(self):
        import struct
        from emulator import Device

        payload = struct.pack("<IIII", 2, 1, 1, 0) + bytes([25, 10, 5, 255, 30, 60, 90, 255])

        class FragmentedStream(io.BytesIO):
            def __init__(self, response):
                super().__init__(response)
                self.sent = []

            def recv_into(self, destination):
                return self.readinto(destination[:3])

            def recv(self, count):
                return self.read(count)

            def sendall(self, request):
                self.sent.append(request)

        stream = FragmentedStream(b"OKAYOKAY" + payload)
        timings = {}
        with patch("benchmark_capture.socket.create_connection", return_value=stream) as connect, \
             patch("benchmark_capture.perf_counter_ns", side_effect=[0, 4_000_000, 29_000_000, 39_000_000, 41_000_000]):
            frame = raw_loopback_capture("127.0.0.1:6610", 5037, 2, 1, "37", timings=timings)
        connect.assert_called_once_with(("127.0.0.1", 5037), timeout=5)
        self.assertEqual(stream.sent, [b"001dhost:transport:127.0.0.1:6610", b"0014exec:screencap -d 37"])
        self.assertEqual(frame, payload)
        np.testing.assert_array_equal(Device.decode_raw(frame), Device.decode_raw(payload))
        self.assertEqual(timings, {"host_transport_selection": 4.0, "capture_to_raw_header": 25.0,
                                   "raw_payload_receive": 10.0, "raw_stream_close": 2.0})

        failures = (
            (b"FAIL", "rejected"),
            (b"OKAYFAIL", "rejected"),
            (b"OKAYOKAY" + payload[:18], "expected byte count"),
            (b"OKAYOKAY" + struct.pack("<IIII", 2, 1, 2, 0) + payload[16:], "pixel format"),
            (b"OKAYOKAY" + struct.pack("<IIII", 1, 1, 1, 0) + payload[16:], "frame size"),
            (b"OKAYOKAY" + payload + b"extra", "trailing bytes"),
        )
        for response, expected in failures:
            with self.subTest(expected=expected):
                with patch("benchmark_capture.socket.create_connection", return_value=FragmentedStream(response)):
                    with self.assertRaisesRegex(ValueError, expected):
                        raw_loopback_capture("127.0.0.1:6610", 5037, 2, 1, None)

    def test_loopback_capture_rejects_unbound_or_invalid_request_before_connecting(self):
        cases = (
            ("192.0.2.1:6610", 5037, 2, 1, None),
            ("127.0.0.1:65536", 5037, 2, 1, None),
            ("127.0.0.1:6610", None, 2, 1, None),
            ("127.0.0.1:6610", 5037, 0, 1, None),
            ("127.0.0.1:6610", 5037, 8193, 1, None),
            ("127.0.0.1:6610", 5037, 2, 1, "37 invalid"),
        )
        with patch("benchmark_capture.socket.create_connection") as connect:
            for args in cases:
                with self.subTest(args=args):
                    with self.assertRaises(ValueError):
                        raw_loopback_capture(*args)
        connect.assert_not_called()

    def test_split_difficulty_requires_two_aligned_words_at_the_observed_spacing(self):
        reader = s.Reader.__new__(s.Reader)
        cases = (
            ([("Evenly matched", 930, 513)], "evenly matched"),
            ([("matched", 1002, 513), ("Evenly", 851, 514)], "evenly matched"),
            ([("Evenly", 851, 478), ("matched", 1002, 513)], None),
            ([("matched", 851, 513), ("Evenly", 1002, 513)], None),
            ([("Evenly", 851, 513), ("matched", 900, 513)], None),
            ([("Evenly", 851, 513), ("matched", 1002, 513), ("Not", 790, 513)], None),
            ([("Not", 790, 513), ("Evenly matched", 930, 513)], None),
        )
        for words, expected in cases:
            with self.subTest(words=words):
                reader.read = lambda im, *box: words
                self.assertEqual(reader.encounter_difficulty(None), expected)

    def test_fixed_order_headers_use_only_exact_confident_reads_on_the_current_frame(self):
        reader = s.Reader.__new__(s.Reader)
        reader.frame, reader.crops = None, {}
        reader.ocr_calls = reader.ocr_seconds = 0
        reader.scene_ocr = None
        reader.ocr = Mock(side_effect=[
            SimpleNamespace(txts=("Choose Army",), scores=(.995,)),
            SimpleNamespace(txts=("Sweep",), scores=(.998,)),
            SimpleNamespace(txts=("Choose Army",), scores=(.97,)),
            SimpleNamespace(txts=("Choose Army",), scores=(.998,)),
            SimpleNamespace(txts=("Sweep Squad",), scores=(.999,)),
        ])
        reader.read = Mock(return_value=[])
        initial = np.zeros((360, 640, 3), dtype=np.uint8)
        self.assertTrue(reader.shared_order_header(initial))
        self.assertTrue(reader.shared_order_header(initial))
        reader.read.assert_not_called()
        self.assertEqual(reader.ocr_calls, 2)
        self.assertFalse(reader.shared_order_header(initial.copy()))
        self.assertEqual(reader.ocr_calls, 3)
        self.assertFalse(reader.shared_order_header(initial.copy()))
        self.assertEqual(reader.ocr_calls, 5)
        self.assertEqual(reader.read.call_count, 2)
        self.assertTrue(all(call.kwargs == {"use_det": False, "use_cls": False, "use_rec": True}
                            for call in reader.ocr.call_args_list))

    def test_shared_headers_require_both_exact_labels_in_their_zones(self):
        reader = s.Reader.__new__(s.Reader)
        reader.shared_order_ocr = True
        reader.scene_ocr = None
        reader.read_fixed_line = lambda frame, box: None
        headers = [("Choose Army", 195, 63), ("Sweep", 871, 64)]
        reader.read = lambda frame, *box, scene=False: headers
        self.assertTrue(reader.shared_order_header(None))
        for token in (("Sweep Squad", 871, 64), ("Sweep", 500, 64), ("Sweep", 871, 105)):
            headers[1] = token
            self.assertFalse(reader.shared_order_header(None))
        headers[1] = ("Sweep", 871, 64)
        headers.append(("Sweep", 895, 64))
        self.assertFalse(reader.shared_order_header(None))

    def test_shared_difficulty_uses_footer_and_preserves_ambiguous_label_fallback(self):
        reader = s.Reader.__new__(s.Reader)
        reader.shared_order_ocr = True
        footer = [("Evenly matched", 939, 519), ("20/122", 995, 735)]
        narrow = [("Evenly", 850, 519), ("matched", 1002, 521)]
        reads = []

        def read(frame, *box):
            reads.append(box)
            return footer if box == (470, 473, 1438, 805) else narrow

        reader.read = read
        self.assertEqual(reader.encounter_difficulty(None), "evenly matched")
        self.assertEqual(reads, [(470, 473, 1438, 805), (690, 473, 1185, 542)])
        reads.clear()
        footer[0] = ("matched", 1002, 521)
        self.assertEqual(reader.encounter_difficulty(None), "evenly matched")
        self.assertEqual(reads, [(470, 473, 1438, 805), (690, 473, 1185, 542)])
        footer[:] = [("Not", 790, 498), ("Evenly matched", 939, 519)]
        narrow[:] = footer
        self.assertIsNone(reader.encounter_difficulty(None))

    def test_countdown_does_not_mask_a_label_or_hide_a_competing_difficulty(self):
        reader = s.Reader.__new__(s.Reader)
        reader.shared_order_ocr = True
        image = np.zeros((1080, 1920, 3), dtype=np.uint8)
        timer = [("Mobkdisappears", 867, 478), ("in:02:53:141", 1033, 480)]
        complete = [("Evenly matched", 939, 530)]
        shared = [*timer, *complete]
        narrow = [*timer, ("matched", 1004, 530)]
        reader.read = lambda frame, *box: shared if box[0] == 470 else narrow
        reader.faded_order_banner = Mock(return_value="evenly matched")
        self.assertEqual(reader.encounter_difficulty(image), "evenly matched")
        self.assertEqual(reader.order_banner(image), "evenly matched")
        reader.faded_order_banner.assert_called_once_with(image)
        for conflicting in ([("Not", 790, 498), *complete], [("Overwhelming", 931, 529)],
                            [*complete, ("Hard", 1020, 532)], [*complete, *complete]):
            with self.subTest(conflicting=conflicting):
                narrow[:] = [*timer, *conflicting]
                reader.faded_order_banner.reset_mock()
                self.assertIsNone(reader.encounter_difficulty(image))
                self.assertEqual(reader.order_banner(image),
                                 "overwhelming" if conflicting == [("Overwhelming", 931, 529)] else None)
                reader.faded_order_banner.assert_not_called()
        shared[:] = timer
        narrow[:] = timer
        reader.faded_order_banner.return_value = None
        self.assertIsNone(reader.encounter_difficulty(image))

    def test_focused_march_binds_destination_and_named_countdown(self):
        reader = s.Reader.__new__(s.Reader)
        reader.screen = lambda frame: frame
        card = [("42", 1040, 157), ("Gandalf the White", 1148, 148),
                ("620,700", 1115, 308), ("632,714", 1285, 307)]
        overlay = [("Gandalf the White", 733, 281), ("00:00:45", 734, 298)]
        reader.read = lambda frame, *box: card if box == (1010, 114, 1390, 328) else overlay
        self.assertEqual(reader.observed_sweeping_marches("map"),
                         ({"commander": "Gandalf the White", "coordinates": [632, 714], "remaining_seconds": 45},))
        self.assertEqual(reader.observed_sweeping_marches("reports"), ())
        for wrong in (("00:00:45", 910, 298), ("00:00:00", 734, 298), ("00:00:45", 734, 330)):
            overlay[1] = wrong
            self.assertEqual(reader.observed_sweeping_marches("map"), ())
        overlay[1] = ("00:00:45", 734, 298)
        card[3] = ("620,700", 1285, 307)
        self.assertEqual(reader.observed_sweeping_marches("map"), ())

    def test_dain_route_normalizes_only_the_observed_letter_variant(self):
        reader = s.Reader.__new__(s.Reader)
        reader.screen = lambda frame: "map"
        card = [("Dáin lronfoot", 1130, 149), ("620,700", 1115, 308), ("632,714", 1285, 307)]
        overlay = [("Dáin Ironfoot", 733, 281), ("00:00:45", 734, 298)]
        reader.read = lambda frame, *box: card if box == (1010, 114, 1390, 328) else overlay
        self.assertEqual(reader.observed_sweeping_marches(None),
                         ({"commander": "Dáin Ironfoot", "coordinates": [632, 714], "remaining_seconds": 45},))
        overlay[0] = ("Dáin Irofoot", 733, 281)
        self.assertEqual(reader.observed_sweeping_marches(None), ())

    def test_focused_march_reads_one_clipped_overlay_letter_with_a_unique_native_timer(self):
        reader = s.Reader.__new__(s.Reader)
        reader.screen = lambda frame: "map"
        card = [("Aragorn II, King of Men", 1148, 148),
                ("566,930", 1115, 308), ("577,940", 1285, 307)]
        label = ("ragorn ll, King of Men", 747, 282)
        timer = ("00:00:51", 741, 301)
        overlay = [label, timer]
        reader.read = lambda frame, *box: card if box == (1010, 114, 1390, 328) else overlay
        rail = [(367, 51)]
        reader.march_shortcut_countdowns = lambda frame: rail
        self.assertEqual(reader.observed_sweeping_marches(None),
                         ({"commander": "Aragorn II, King of Men", "coordinates": [577, 940],
                           "remaining_seconds": 51},))
        for bad_rail in ([], [(367, 50)], [(367, 51), (450, 51)]):
            rail[:] = bad_rail
            self.assertEqual(reader.observed_sweeping_marches(None), ())
        rail[:] = [(367, 51)]
        for wrong in ("ragorn l, King of Men", "aragorn II, King of Men II", "ragom II, King of Men"):
            overlay[0] = (wrong, 747, 282)
            self.assertEqual(reader.observed_sweeping_marches(None), ())
        overlay[:] = [label, timer, ("ragorn II, King of Men", 806, 343), ("00:00:51", 806, 360)]
        self.assertEqual(reader.observed_sweeping_marches(None), ())

    def test_battle_detail_handles_level_joined_to_commander_name(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = {
            (915, 23, 1438, 97): [("2027/01/01 01:02:03 (UTC) (101,202)", 1100, 76)],
            (532, 341, 853, 388): [("42Gandalf the White", 635, 367)],
            (1070, 341, 1220, 396): [("40 Brigand", 1120, 365)],
        }
        reader.read = lambda im, *box: tokens[box]
        self.assertEqual(reader.battle_detail(None)["commander"], "Gandalf the White")

    def test_conscript_observer_leaves_non_idle_and_missing_slots_unknown(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = [("Queue", 98, 643), ("Idle", 174, 690), ("Idle", 392, 748),
                  ("00:00:40", 172, 749), ("Idle", 394, 710)]
        reader.read = lambda im, *box: tokens
        reader.find_text = lambda im, pattern, box: None
        self.assertEqual(reader.conscript_status(None), {"panel": "conscript", "empty_draft": None, "draft": None, "running_slots": {},
                         "visible_slots": {"upper_left": "idle", "upper_right": None,
                                           "lower_left": None, "lower_right": "idle"}})
        tokens.pop(0)
        self.assertIsNone(reader.conscript_status(None))

    def test_conscript_idle_prompt_uses_an_exact_line_and_falls_back_on_partial_text(self):
        reader = s.Reader.__new__(s.Reader)
        reader.read = Mock(return_value=[("Queue", 99, 642), ("Idle", 174, 691), ("Idle", 393, 691),
                                         ("Idle", 174, 748), ("Idle", 393, 748)])
        reader.read_fixed_line = Mock(return_value="Drag any unit to conscript it")
        reader.find_text = Mock(return_value=None)
        frame = np.zeros((360, 640, 3), dtype=np.uint8)

        self.assertTrue(reader.conscript_status(frame)["empty_draft"])
        reader.find_text.assert_not_called()

        reader.read_fixed_line.return_value = "Drag any unit to conscript"
        self.assertIsNone(reader.conscript_status(frame)["empty_draft"])
        reader.find_text.assert_called_once()

    def test_conscript_draft_needs_matching_quantity_and_timer_above_a_slider(self):
        reader = s.Reader.__new__(s.Reader)
        queue = [("Queue", 99, 642), ("+50", 139, 679), ("00:00:40", 173, 700),
                 ("Idle", 393, 691), ("Idle", 173, 747), ("Idle", 393, 748)]
        slider = [("+50", 165, 304), ("00:00:40", 274, 302)]
        reader.read = lambda im, *box: queue if box == (43, 625, 495, 774) else slider
        reader.find_text = lambda im, pattern, box: None
        self.assertEqual(reader.conscript_status(None)["draft"],
                         {"position": "upper_left", "quantity": 50, "duration_seconds": 40})
        self.assertIsNone(reader.conscript_status(None)["visible_slots"]["upper_left"])
        slider[1] = ("00:00:49", 274, 302)
        self.assertIsNone(reader.conscript_status(None)["draft"])
        slider[1] = ("00:00:40", 274, 302)
        slider.extend([("+50", 630, 370), ("00:00:40", 727, 370)])
        self.assertIsNone(reader.conscript_status(None)["draft"])

    def test_running_conscript_timer_requires_its_own_busy_label_without_a_draft(self):
        reader = s.Reader.__new__(s.Reader)
        queue = [("Queue", 99, 642), ("Conscripting", 187, 681), ("00:06:38", 200, 702),
                 ("Idle", 393, 691), ("Conscripting", 187, 737), ("00:02:15", 200, 758),
                 ("00:02:33", 396, 758)]
        reader.read = lambda im, *box: queue
        reader.find_text = lambda im, pattern, box: (660, 730)
        status = reader.conscript_status(None)
        self.assertEqual(status["running_slots"], {"upper_left": {"remaining_seconds": 398},
                                                   "lower_left": {"remaining_seconds": 135}})
        queue.append(("+50", 135, 680))
        queue.append(("00:02:59", 200, 750))
        self.assertEqual(reader.conscript_status(None)["running_slots"], {})

    def test_active_treatment_requires_matching_footer_label_amount_and_countdown(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = [("In treatment 1,100/1,155", 820, 641), ("04:01:03", 1188, 642)]
        reader.read = lambda im, *box: tokens
        self.assertEqual(reader.active_treatment(None), {"displayed_numerator": 1100, "units": 1155,
                                                          "remaining_seconds": 14463})
        tokens[:1] = [("In treatment", 726, 641), ("t1,100/1,155", 883, 642)]
        self.assertEqual(reader.active_treatment(None)["units"], 1155)
        tokens[0] = ("Wounded", 726, 641)
        self.assertIsNone(reader.active_treatment(None))
        tokens[0] = ("In treatment", 726, 641)
        tokens[-1] = ("04:01:63", 1188, 642)
        self.assertIsNone(reader.active_treatment(None))

    def test_active_treatment_accepts_the_observed_pipe_for_one_exact_footer_ratio(self):
        reader = s.Reader.__new__(s.Reader)
        label = ("In treatment", 725, 641)
        timer = ("00:09:47", 1189, 642)
        quantity = ("477|477", 850, 641)
        expected = {"displayed_numerator": 477, "units": 477, "remaining_seconds": 587}
        self.assertEqual(reader.active_treatment_tokens([label, quantity, timer]), expected)
        self.assertEqual(reader.active_treatment_tokens([("In treatment 477|477", 820, 641), timer]), expected)
        for invalid in ([quantity, timer], [label, ("4771|477", 850, 641), timer],
                        [label, ("477||477", 850, 641), timer], [label, quantity, quantity, timer],
                        [label, quantity, ("00:09:47", 1189, 655)]):
            with self.subTest(invalid=invalid):
                self.assertIsNone(reader.active_treatment_tokens(invalid))

    def test_treatment_speed_requires_exact_label_and_owned_count_in_the_same_lane(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = [("Treatment Speed+", 728, 120), ("01:22:13", 727, 210), ("Finish NOW", 1075, 224),
                  ("Treatment Speed+ (30 minutes)", 565, 459), ("29", 354, 529), ("Use", 1098, 492),
                  ("Treatment Speed+ (3 hours)", 546, 587), ("11", 355, 658), ("Use", 1098, 621)]
        reader.read = lambda im, *box: tokens
        observed = reader.treatment_speed_inventory(None)
        self.assertEqual(observed["remaining_seconds"], 4933)
        self.assertEqual(observed["visible_items"], {
            "Treatment Speed+ (30 minutes)": {"owned": 29, "seconds": 1800},
            "Treatment Speed+ (3 hours)": {"owned": 11, "seconds": 10800},
        })
        tokens[4] = ("29", 354, 470)
        self.assertNotIn("Treatment Speed+ (30 minutes)", reader.treatment_speed_inventory(None)["visible_items"])
        tokens[0] = ("Training Speed+", 728, 120)
        self.assertIsNone(reader.treatment_speed_inventory(None))

    def test_open_experience_tooltip_requires_title_gain_and_matching_tile_amount(self):
        reader = s.Reader.__new__(s.Reader)
        title = ("Fellowship EXP", 492, 381)
        label = ("3998 Fellowship EXP gained", 453, 492)
        tokens = [title, label]
        amounts = [("39,988", 545, 611), ("3,998", 673, 610), ("10,950", 791, 611)]
        reader.read = lambda im, *box: tokens if box == (140, 308, 1400, 518) else amounts
        self.assertEqual(reader.open_experience_tooltip(None), {"type": "fellowship_xp", "amount": 3998})
        tokens[1] = ("3998 Commander EXP gained", 453, 492)
        self.assertIsNone(reader.open_experience_tooltip(None))
        tokens[1] = label
        amounts[1] = ("3,,998", 673, 610)
        self.assertIsNone(reader.open_experience_tooltip(None))
        amounts[1] = ("3,998", 741, 610)
        self.assertIsNone(reader.open_experience_tooltip(None))

    def test_unsubmitted_treatment_uses_exact_cost_and_ignores_rounded_stock(self):
        reader = s.Reader.__new__(s.Reader)
        tokens = {
            (570, 709, 1350, 779): [("Select all", 825, 745), ("Treat", 1156, 745)],
            (650, 605, 1370, 692): [("410.7+3.4/1,000", 770, 640), ("3,360/1.2m", 1080, 643),
                                    ("00:14:00", 1270, 643)],
        }
        reader.read = lambda im, *box: tokens[box]
        self.assertEqual(reader.treatment_draft(None), {"grain_cost": 3360, "duration_seconds": 840})
        tokens[(650, 605, 1370, 692)][-1] = ("00:14:69", 1270, 643)
        self.assertIsNone(reader.treatment_draft(None))
        tokens[(650, 605, 1370, 692)][1:] = [("0/1.2m", 1080, 643), ("00:00:00", 1270, 643)]
        self.assertEqual(reader.treatment_draft(None), {"grain_cost": 0, "duration_seconds": 0})
        tokens[(570, 709, 1350, 779)].pop()
        self.assertIsNone(reader.treatment_draft(None))

    def test_native_capture_fallback_uses_the_same_transport_deadline(self):
        device = object.__new__(s.Device)
        device.raw_supported = True
        device.capture_id = (None,)
        expected = np.full((12, 20, 3), 88, dtype=np.uint8)
        encoded = s.cv2.imencode(".png", expected)[1].tobytes()
        device.sh = Mock(side_effect=(b"unexpected raw layout", encoded))
        with patch("emulator.perf_counter", side_effect=(10.0, 10.0, 10.75)):
            result = device.capture_within(1)
        np.testing.assert_array_equal(result, expected)
        self.assertFalse(device.raw_supported)
        self.assertEqual([(call.args[0], call.kwargs["timeout"]) for call in device.sh.call_args_list],
                         [("screencap", 1.0), ("screencap -p", .25)])

    def test_raw_screenshot_rejects_unqualified_header_and_preserves_pixels(self):
        import struct
        from emulator import Device
        data = bytes([255, 0, 5, 255, 0, 7, 24, 255])
        self.assertIsNone(Device.decode_raw(struct.pack("<IIII", 2, 1, 2, 0) + data))
        self.assertIsNone(Device.decode_raw(struct.pack("<IIII", 2, 1, 1, 0) + data[:4]))
        actual = Device.decode_raw(struct.pack("<IIII", 2, 1, 1, 0) + data)
        self.assertEqual(actual.tolist(), [[[5, 0, 255], [24, 7, 0]]])

    def test_highlight_requires_actual_brightness_in_expected_region(self):
        image = np.zeros((796, 1420, 3), dtype=np.uint8)
        self.assertFalse(s.Sweeper.report_highlighted(image, 177))
        image[138:205, 63] = 225
        self.assertTrue(s.Sweeper.report_highlighted(image, 177))
        self.assertFalse(s.Sweeper.report_highlighted(image, 279))


if __name__ == "__main__":
    unittest.main()
