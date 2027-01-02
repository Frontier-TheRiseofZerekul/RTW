"""Test the actual Tk widgets without showing a window or starting BlueStacks."""
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from control import atomic_json, read_object, runner_source, runner_source_times
from launcher_model import LauncherProcess, Settings


ROOT = Path(__file__).resolve().parent


def copy_runner_files(folder):
    # Keep temporary archive copies usable as the runner's source list changes.
    for path in ROOT.iterdir():
        if path.suffix == ".py" and not path.name.startswith("test_") or path.name == "troop_catalog.test5.json":
            shutil.copyfile(path, folder / path.name)


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)

    def test_runner_identity_includes_live_fort_adapter(self):
        copy_runner_files(self.path)
        before = runner_source(self.path)
        times = runner_source_times(self.path)
        adapter = self.path / "fort_live.py"
        with adapter.open("ab") as file:
            file.write(b"\n# changed live adapter\n")
        self.assertNotEqual(runner_source(self.path)["source_sha256"], before["source_sha256"])
        self.assertNotEqual(runner_source_times(self.path), times)

    def test_file_conflict_blocks_edit_and_preserves_newer_plan(self):
        model = Settings(self.path)
        model.save({"plan_id": "prior"}, {"adb_server_port": 5038})
        other = Settings(self.path)
        other.save({"plan_id": "other"}, other.config)
        with self.assertRaisesRegex(ValueError, "changed on disk"):
            model.save({"plan_id": "replacement"}, model.config)
        self.assertEqual(read_object(self.path / "plan.json", {}), {"plan_id": "other"})

    def test_invalid_plan_does_not_write_config(self):
        model = Settings(self.path)
        with self.assertRaises(ValueError):
            model.save({"selection": {"include": ["A"], "exclude": ["A"]}}, {"adb_server_port": 5038})
        self.assertEqual(list(self.path.iterdir()), [])

    def test_repair_invalid_json_does_not_replace_unrelated_settings(self):
        self.path.joinpath("plan.json").write_text("{", encoding="utf-8")
        self.path.joinpath("config.json").write_text('{"adb_server_port": 5038}', encoding="utf-8")
        model = Settings(self.path)
        self.assertTrue(model.errors)
        model.save({}, model.config)
        self.assertFalse(model.errors)
        self.assertEqual(read_object(self.path / "plan.json", {}), {})
        self.assertEqual(read_object(self.path / "config.json", {}), {"adb_server_port": 5038})

    def test_background_job_receives_stop_without_emulator_or_console(self):
        copy_runner_files(self.path)
        self.path.joinpath("sweeper.py").write_text(
            "import os,time\nwhile not os.path.isfile(os.environ['RTW_SWEEPER_STOP_FILE']): time.sleep(.01)\n"
            "print('stopped')\n", encoding="utf-8")
        run = LauncherProcess(self.path)
        run.start()
        self.assertTrue(run.running)
        run.stop()
        deadline = time.monotonic() + 5
        while run.refresh() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(run.last_exit, 0)
        self.assertIn("stopped", run.log_path.read_text(encoding="utf-8"))

    def test_dry_run_starts_only_requested_command(self):
        copy_runner_files(self.path)
        self.path.joinpath("sweeper.py").write_text("import sys; print(*sys.argv[1:])", encoding="utf-8")
        run = LauncherProcess(self.path)
        run.start("--dry-run")
        deadline = time.monotonic() + 5
        while run.refresh() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(run.last_exit, 0)
        self.assertEqual(run.log_path.read_text(encoding="utf-8").strip(), "--dry-run")

    def test_start_rejects_source_changed_after_launcher_opened(self):
        copy_runner_files(self.path)
        run = LauncherProcess(self.path)
        self.path.joinpath("sweeper.py").write_text("raise AssertionError('wrong build')", encoding="utf-8")
        with patch("launcher_model.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "build changed"):
                run.start("--dry-run")
        spawn.assert_not_called()


class WidgetTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            from launcher import Launcher
        except ImportError as error:
            self.skipTest(f"Tk unavailable: {error}")
        try:
            root = tk.Tk()
            root.withdraw()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root = root
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(root.destroy)
        self.path = Path(folder.name)
        copy_runner_files(self.path)
        shutil.copyfile(ROOT / "plan.expanded.example.json", self.path / "plan.json")
        self.path.joinpath("config.json").write_text('{"search_from_stationed_armies": false}', encoding="utf-8")
        self.gui = Launcher(root, self.path)
        root.update_idletasks()

    def observed_troops(self):
        observation = {
            "commander": "Balin", "observed_at": time.time(), "capacity": 500,
            "army": {"Dwarven Footmen": 100, "Guardian": 50}, "stock": {"Dwarven Footmen": 500, "Guardian": 300},
            "command_cost": {"Dwarven Footmen": 1, "Guardian": 2},
            "eligible": ["Dwarven Footmen", "Guardian"], "complete_roster": True,
        }
        self.gui.last_report = {"troop_roster": {"Balin": observation}}
        form = self.gui.forms["Troops", "troops"]
        form.troop_select.set("Balin")
        form.refresh_troops()
        return form, observation

    def test_activity_displays_the_verified_overnight_report(self):
        report = self.path / "overnight-summary.json"
        atomic_json(report, {"window": {"start": 1798885620, "as_of": 1798885680},
                             "totals": {"verified_battles": 6, "peak_observed_outbound": 4,
                                        "rewards": {"mathom_coins": {"known_total": None, "unknown": 6},
                                                    "gems": {"known_total": 90, "unknown": 5}}}})
        with patch.dict("os.environ", {"RTA_OVERNIGHT_REPORT": str(report)}):
            self.gui.refresh()
        activity = self.gui.report_text.get("1.0", "end")
        self.assertIn("6 verified battles", activity)
        self.assertIn("Mathom coins · no readable battle reward evidence", activity)
        self.assertIn("Gems · 90 verified · 5 unreadable", activity)

    def test_exact_troop_picker_only_offers_observed_types_and_projects_weighted_command(self):
        form, observation = self.observed_troops()
        manual = form.controls["manual"][2]
        self.assertEqual(form.troop_names(), ["Dwarven Footmen", "Guardian"])
        with patch("launcher.Dialog") as dialog:
            manual.edit(False)
        fields, choices, accept = (dialog.call_args.args[pos] for pos in (2, 4, 5))
        self.assertEqual(fields["name"][1], "verified_troop")
        self.assertEqual(choices("verified_troop"), ["Dwarven Footmen", "Guardian"])
        with self.assertRaisesRegex(ValueError, "observed troop"):
            accept({"name": "Unseen troop", "count": 80})
        accept({"name": "Guardian", "count": 80})
        self.assertEqual(manual.tree.item("0", "values")[:3], ("80", "2", "300"))
        self.assertIn("260 used · 240 remaining", manual.details.cget("text"))
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        self.assertEqual(read_object(self.path / "plan.json", {})["troops"]["manual"], {"Guardian": 80})
        observation["observed_at"] -= 60
        form.refresh_troops()
        self.assertIn("Stale observation", manual.details.cget("text"))
        self.assertNotIn("260 used", manual.details.cget("text"))

    def test_percentage_mix_validates_the_total_and_roundtrips_inherited_and_disabled_overrides(self):
        form, _ = self.observed_troops()
        ratios = form.controls["ratios"][2]
        ratios.set({"Guardian": 32.5, "Dwarven Footmen": 67})
        form.refresh_troops()
        self.assertIn("99.5% assigned", ratios.details.cget("text"))
        path = self.path / "plan.json"
        saved = path.read_bytes()
        self.assertFalse(self.gui.save())
        self.assertEqual(path.read_bytes(), saved)

        ratios.set({"Guardian": 32.5, "Dwarven Footmen": 67.5})
        form.controls["ratio_basis"][1].set("Command capacity")
        overrides = form.controls["commanders"][2]
        overrides.set({"Balin": {"ratios": {}}, "Dáin": {"ratios": {"Guardian": 100}}, "Isildur": {}})
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        troops = read_object(path, {})["troops"]
        self.assertEqual(troops["ratios"], {"Guardian": 32.5, "Dwarven Footmen": 67.5})
        self.assertEqual(troops["ratio_basis"], "command")
        self.assertEqual(troops["commanders"], {"Balin": {"ratios": {}}, "Dáin": {"ratios": {"Guardian": 100}}, "Isildur": {}})
        self.assertFalse(self.gui.runner.running)

    def test_partial_outfit_observation_displays_stock_without_claiming_command_cost(self):
        self.gui.inspect_started = time.time()
        self.gui.remember_outfit(
            '{"panel":"outfit_reserves","commander":"Balin","command":{"used":300,"capacity":500},'
            '"visible_reserves":{"Guardian":100,"Dwarven Footmen":null},"complete_roster":false}'
        )
        form = self.gui.forms["Troops", "troops"]
        form.troop_select.set("Balin")
        manual = form.controls["manual"][2]
        manual.set({"Guardian": 80})
        form.refresh_troops()
        self.assertEqual(manual.tree.item("0", "values")[:3], ("80", "Unknown", "100"))
        self.assertIn("300 used · 200 remaining · capacity 500", manual.details.cget("text"))
        self.assertIn("visible stock only", manual.details.cget("text"))
        form.troop_select.set("Dáin")
        form.refresh_troops()
        self.assertIn("capacity unknown", manual.details.cget("text"))

    def test_widgets_show_hybrid_roster_and_save_changes_through_same_validator(self):
        before = self.path.joinpath("plan.json").read_bytes()
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertEqual(before, ROOT.joinpath("plan.expanded.example.json").read_bytes())
        controls = self.gui.forms["Commanders", "selection"].controls
        self.assertEqual(controls["include"][2].get(), ["Isildur", "Gandalf the White"])
        controls["max_total_commanders"][1].set("1")
        self.assertFalse(self.gui.save())
        self.assertIn("exceeds", self.gui.message.cget("text"))
        self.assertEqual(self.path.joinpath("plan.json").read_bytes(), before)
        controls["max_total_commanders"][1].set("6")
        self.assertTrue(self.gui.save())
        self.assertEqual(read_object(self.path / "plan.json", {})["selection"]["max_total_commanders"], 6)
        self.assertIs(read_object(self.path / "config.json", {})["search_from_stationed_armies"], False)

    def test_fort_edit_preserves_local_sweep_and_exact_connection_settings(self):
        plan_path = self.path / "plan.json"
        config_path = self.path / "config.json"
        plan = read_object(plan_path, {})
        plan["local_search_radius"] = 40
        plan["selection"]["auto"]["min_troops"] = 100
        plan["levy"] = {"claim_sequence": []}
        plan["forts"] = {
            "enabled": True, "preferred": ["315,480", "333,468"], "excluded": ["380,471"],
        }
        config = {"adb_server_port": None, "display_id": None, "adb_path": "", "ocr_width": None}
        atomic_json(plan_path, plan)
        atomic_json(config_path, config)
        self.gui.reload()
        before = plan_path.read_bytes(), config_path.read_bytes()
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        self.assertEqual((plan_path.read_bytes(), config_path.read_bytes()), before)

        forts = self.gui.forms["Fort bases", "forts"].controls
        forts["preferred"][2].set(["333,468", "315,480"])
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        plan["forts"]["preferred"].reverse()
        self.assertEqual(read_object(plan_path, {}), plan)
        self.assertEqual(config_path.read_bytes(), before[1])

    def test_return_speedup_settings_use_the_shared_validator_and_stay_optional(self):
        form = self.gui.forms["Commanders", "recall_speedups"].controls
        self.assertNotIn("recall_speedups", read_object(self.path / "plan.json", {}))
        form["enabled"][1].set(True)
        form["min_remaining_seconds"][1].set("60")
        form["max_item_seconds"][1].set("60")
        form["priorities"][2].set(["Return 1m"])
        form["keep_items"][1].set("4")
        form["max_items_per_session"][1].set("2")
        self.assertTrue(self.gui.save())
        config = read_object(self.path / "plan.json", {})["recall_speedups"]
        self.assertEqual(config["priorities"], ["Return 1m"])
        self.assertEqual(config["keep_items"], 4)
        self.assertFalse(self.gui.runner.running)

    def test_gold_levy_form_preserves_default_and_allows_optional_gem_limits(self):
        path = self.path / "plan.json"
        form = self.gui.forms["Gold Levy", "levy"].controls
        self.assertFalse(form["double_with_gems"][1].get())
        form["enabled"][1].set(True)
        form["max_claims_per_session"][1].set("2")
        self.assertTrue(self.gui.save())
        self.assertFalse(read_object(path, {})["levy"].get("double_with_gems", False))
        form["double_with_gems"][1].set(True)
        self.assertTrue(self.gui.save())
        self.assertIs(read_object(path, {})["levy"]["double_with_gems"], True)
        form["max_gems_per_claim"][1].set("5")
        form["max_gems_per_session"][1].set("10")
        form["gem_reserve"][1].set("100")
        self.assertTrue(self.gui.save())
        saved = read_object(path, {})["levy"]
        self.assertIs(saved["double_with_gems"], True)
        self.assertEqual(saved["gem_reserve"], 100)
        form["max_claims_per_session"][1].set("Unlimited")
        form["claim_sequence"][1].set("double, free, double, free, double")
        form["require_double"][1].set(True)
        self.assertTrue(self.gui.save())
        saved = read_object(path, {})["levy"]
        self.assertEqual(saved["claim_sequence"], ["double", "free", "double", "free", "double"])
        self.assertIs(saved["require_double"], True)
        self.assertIsNone(saved["max_claims_per_session"])
        self.assertFalse(self.gui.runner.running)

    def test_controls_sync_pause_and_resume_without_starting_the_runner(self):
        self.assertEqual(self.gui.pause_button.cget("text"), "Resume")
        self.gui.pause_button.invoke()
        self.assertEqual(self.gui.pause_button.cget("text"), "Pause")
        self.assertFalse(read_object(self.path / "plan.json", {})["paused"])
        self.gui.pause_button.invoke()
        self.assertTrue(read_object(self.path / "plan.json", {})["paused"])
        self.assertFalse(self.gui.runner.running)
        self.assertFalse((self.path / ".tmp").exists())

    def test_pause_identifies_the_saved_plan_when_headless_used_a_different_file(self):
        headless = self.path / "observed-plan.json"
        atomic_json(headless, {"paused": False})
        atomic_json(self.path / "report.json", {
            "state": "observed sweeps", "run_context": {"plan_file": str(headless)},
        })
        self.gui.refresh()
        self.assertEqual(self.gui.pause_button.cget("text"), "Resume saved plan")
        self.assertIn(f"Runner plan {headless}", self.gui.report_text.get("1.0", "end-1c"))
        self.gui.pause_button.invoke()
        self.assertIn("last runner used a different plan", self.gui.message.cget("text"))
        self.assertFalse(read_object(self.path / "plan.json", {})["paused"])
        self.assertFalse(read_object(headless, {})["paused"])

    def test_dry_run_validates_unsaved_form_values_without_applying_them(self):
        plan_path, config_path = self.path / "plan.json", self.path / "config.json"
        before = plan_path.read_bytes(), config_path.read_bytes()
        self.gui.forms["Commanders", ""].controls["local_search_radius"][1].set("40")
        self.gui.forms["Connection", ""].controls["ocr_threads"][1].set("8")
        with patch("launcher_model.subprocess.Popen") as spawn:
            spawn.return_value.poll.return_value = None
            self.gui.start("--dry-run")
            args = spawn.call_args.args[0]
            self.assertEqual((plan_path.read_bytes(), config_path.read_bytes()), before)
            plan = Path(args[args.index("--plan-file") + 1])
            config = Path(args[args.index("--config-file") + 1])
            self.assertEqual(read_object(plan, {})["local_search_radius"], 40)
            self.assertEqual(read_object(config, {})["ocr_threads"], 8)
            spawn.return_value.poll.return_value = 0
            spawn.return_value.returncode = 0
            self.gui.refresh()
        self.assertFalse(plan.exists())
        self.assertFalse(config.exists())

    def test_commander_limits_show_default_number_or_unlimited_and_persist_through_both_views(self):
        controls = self.gui.forms["Commanders", "selection"].controls
        total, concurrent = (controls[key][1] for key in ("max_total_commanders", "max_concurrent"))
        self.assertEqual((total.get(), concurrent.get()), ("5", "2"))
        self.assertIn("Unlimited", controls["max_total_commanders"][2].cget("values"))
        path = self.path / "plan.json"
        before = path.read_bytes()
        total.set("0")
        self.assertFalse(self.gui.save())
        self.assertIn("positive whole number", self.gui.message.cget("text"))
        self.assertEqual(path.read_bytes(), before)

        total.set("Unlimited")
        concurrent.set("Unlimited")
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        saved = read_object(path, {})
        self.assertIsNone(saved["selection"]["max_total_commanders"])
        self.assertIsNone(saved["selection"]["max_concurrent"])
        self.assertEqual((total.get(), concurrent.get()), ("Unlimited", "Unlimited"))

        self.gui.tabs.select(len(self.gui.tabs.tabs()) - 1)
        self.gui.fill(self.gui.plan_editor,
                      '{"session_id":"commander-limits-qa","selection":{"max_total_commanders":125,"max_concurrent":120}}')
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        self.assertEqual((total.get(), concurrent.get()), ("125", "120"))
        self.gui.tabs.select(self.gui.pages["Commanders"])
        total.set("Unlimited")
        concurrent.set("Default")
        self.assertTrue(self.gui.save(), self.gui.message.cget("text"))
        selection = read_object(path, {})["selection"]
        self.assertNotIn("max_concurrent", selection)
        self.assertIsNone(selection["max_total_commanders"])
        self.assertEqual(concurrent.get(), "Default")

    def test_activity_labels_unlimited_concurrency_and_shows_actual_active_count(self):
        self.path.joinpath("report.json").write_text(
            '{"state":"waiting","confirmed_concurrency":6,"requested_concurrency":null}', encoding="utf-8")
        self.gui.refresh()
        activity = self.gui.report_text.get("1.0", "end-1c")
        self.assertIn("Last reported marches 6", activity)
        self.assertIn("Requested limit Unlimited", activity)
        self.assertFalse(self.gui.runner.running)

    def test_activity_shows_the_runner_action_states_and_reasons(self):
        atomic_json(self.path / "report.json", {
            "state": "waiting",
            "actions": {
                "refill": {"state": "Unavailable", "reason": "No live maintenance adapter loaded for this run"},
                "training": {"state": "Waiting", "reason": "Scheduled after the last observed check",
                             "subjects": {"upper_left": "verified job active"}},
                "recall_speedup": {"state": "Waiting", "reason": "No verified return route is eligible for a speedup check"},
            },
        })
        self.gui.refresh()
        activity = self.gui.report_text.get("1.0", "end-1c")
        self.assertIn("Automatic equip / refill · Unavailable · No live maintenance adapter loaded for this run", activity)
        self.assertIn("Barracks · Waiting · Scheduled after the last observed check", activity)
        self.assertIn("upper_left · verified job active", activity)
        self.assertIn("Return speedups · Waiting · No verified return route is eligible for a speedup check", activity)

    def test_activity_surfaces_enabled_forts_with_an_unavailable_transfer_adapter(self):
        atomic_json(self.path / "report.json", {
            "state": "looking for a mob", "effective_plan_revision": "active-plan",
            "forts": {"enabled": True, "transfer_adapter": "unavailable",
                      "catalog": {"revision": "active-plan", "state": "land overview verified"}},
        })
        self.gui.refresh()
        activity = self.gui.report_text.get("1.0", "end-1c")
        self.assertIn("Fort staging · Unavailable · Commander transfers are unavailable in this runner", activity)
        self.assertIn("Native land list · land overview verified", activity)

    def test_activity_waits_for_the_new_process_even_when_session_is_unchanged(self):
        runner = self.gui.runner
        path = self.path / "report.json"
        prior = {"run_id": "prior", "runner_source": runner.source, "session_id": "unchanged",
                 "state": "old sweep", "confirmed_concurrency": 6, "requested_concurrency": None}
        atomic_json(path, prior)
        self.gui.refresh()
        self.assertIn("Last recorded run · old sweep", self.gui.report_text.get("1.0", "end-1c"))
        with patch("launcher_model.subprocess.Popen") as spawn:
            spawn.return_value.poll.return_value = None
            self.assertTrue(self.gui.settings.plan["paused"])
            self.gui.toggle_pause()
            self.gui.start()
        self.assertTrue(runner.run_id)
        self.assertEqual(spawn.call_args.kwargs["env"]["RTA_RUN_ID"], runner.run_id)
        self.assertEqual(self.gui.state.cget("text"), "Starting runner")
        self.assertIn("Waiting for this runner's report", self.gui.report_text.get("1.0", "end-1c"))
        self.assertEqual(read_object(path, {}), prior)

        eta = time.time() + 120
        current = {**prior, "run_id": runner.run_id, "state": "fresh sweep", "confirmed_concurrency": 5,
                   "confirmed_marches": [{"eta_at": eta} for _ in range(5)] + [{"eta_at": eta - 180}]}
        atomic_json(path, {**current, "runner_source": {**runner.source, "checkout": "other checkout"}})
        self.gui.refresh()
        self.assertEqual(self.gui.state.cget("text"), "Starting runner")
        atomic_json(path, current)
        self.gui.refresh()
        self.assertEqual(self.gui.state.cget("text"), "fresh sweep")
        self.assertIn("Outbound by last verified ETA 5 · Requested limit Unlimited",
                      self.gui.report_text.get("1.0", "end-1c"))
        self.assertIn("Retained other orders 1", self.gui.report_text.get("1.0", "end-1c"))
        with patch("launcher.time", return_value=eta + 1):
            self.gui.refresh()
        self.assertIn("Outbound by last verified ETA 0", self.gui.report_text.get("1.0", "end-1c"))
        spawn.return_value.poll.return_value = 130
        spawn.return_value.returncode = 130
        self.gui.refresh()

    def test_json_tab_and_form_share_validation(self):
        self.gui.tabs.select(len(self.gui.tabs.tabs()) - 1)
        self.gui.fill(self.gui.plan_editor, '{"selection":{"include":["Balin"],"exclude":["Balin"]}}')
        self.assertFalse(self.gui.save())
        self.assertIn("overlap", self.gui.message.cget("text"))
        self.gui.fill(self.gui.plan_editor, '{"plan_id":"valid","paused":true}')
        self.assertTrue(self.gui.save())
        self.assertEqual(self.gui.forms["Commanders", ""].controls["plan_id"][1].get(), "valid")

    def test_battle_button_uses_saved_settings_without_writing_pending_edits(self):
        log = []
        self.gui.runner.start = log.append
        plan = self.path / "plan.json"
        saved = plan.read_bytes()
        control = self.gui.forms["Commanders", "selection"].controls["max_total_commanders"][1]
        control.set("1")
        self.gui.battle_inspect_button.invoke()
        self.assertEqual(log, ["--inspect-battle"])
        self.assertEqual(plan.read_bytes(), saved)
        self.assertEqual(control.get(), "1")
