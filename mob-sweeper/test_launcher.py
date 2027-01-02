"""Test the actual Tk widgets without showing a window or starting BlueStacks."""
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from control import read_object
from launcher_model import LauncherProcess, Settings


ROOT = Path(__file__).resolve().parent


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)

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
        self.path.joinpath("sweeper.py").write_text("import sys; print(*sys.argv[1:])", encoding="utf-8")
        run = LauncherProcess(self.path)
        run.start("--dry-run")
        deadline = time.monotonic() + 5
        while run.refresh() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(run.last_exit, 0)
        self.assertEqual(run.log_path.read_text(encoding="utf-8").strip(), "--dry-run")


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
        shutil.copyfile(ROOT / "plan.expanded.example.json", self.path / "plan.json")
        self.path.joinpath("config.json").write_text('{"search_from_stationed_armies": false}', encoding="utf-8")
        self.gui = Launcher(root, self.path)
        root.update_idletasks()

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

    def test_gold_levy_form_preserves_default_and_requires_gem_limits(self):
        path = self.path / "plan.json"
        form = self.gui.forms["Gold Levy", "levy"].controls
        self.assertFalse(form["double_with_gems"][1].get())
        form["enabled"][1].set(True)
        form["max_claims_per_session"][1].set("2")
        self.assertTrue(self.gui.save())
        self.assertFalse(read_object(path, {})["levy"].get("double_with_gems", False))
        form["double_with_gems"][1].set(True)
        self.assertFalse(self.gui.save())
        self.assertIn("gem caps", self.gui.message.cget("text"))
        form["max_gems_per_claim"][1].set("5")
        form["max_gems_per_session"][1].set("10")
        form["gem_reserve"][1].set("100")
        self.assertTrue(self.gui.save())
        saved = read_object(path, {})["levy"]
        self.assertIs(saved["double_with_gems"], True)
        self.assertEqual(saved["gem_reserve"], 100)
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
