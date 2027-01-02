"""Launcher persistence and process controls shared with the console runner."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid

from control import atomic_json, launch_identity, runner_source, validate_config, validate_plan


def launcher_source_times():
    folder = Path(__file__).resolve().parent
    modules = ("launcher.py", "launcher_fields.py", "launcher_model.py", "launcher_troops_model.py")
    stamps = []
    for name in modules:
        stat = (folder / name).stat()
        stamps.append((stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
    return stamps


LAUNCHER_AT_IMPORT = launcher_source_times()


class Settings:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.reload()

    def snapshot(self, name):
        path = self.folder / name
        return path.read_bytes() if path.is_file() else None

    @staticmethod
    def decode(raw):
        return json.loads(raw.decode("utf-8-sig")) if raw is not None else {}

    def reload(self):
        self.plan_raw = self.snapshot("plan.json")
        self.config_raw = self.snapshot("config.json")
        self.errors = []
        for name, data in (("plan", self.plan_raw), ("config", self.config_raw)):
            try:
                value = self.decode(data)
                if not isinstance(value, dict):
                    raise ValueError("must contain a JSON object")
            except (UnicodeError, ValueError) as error:
                self.errors.append(f"{name}.json: {error}")
                value = {}
            setattr(self, name, value)

    def save(self, plan, config):
        validate_plan(plan)
        validate_config(config)
        if self.plan_raw != self.snapshot("plan.json") or self.config_raw != self.snapshot("config.json"):
            raise ValueError("The settings files changed on disk. Reload before saving.")
        if self.plan != plan or any(error.startswith("plan.json:") for error in self.errors):
            if self.plan_raw != self.snapshot("plan.json"):
                raise ValueError("The plan changed on disk. Reload before saving.")
            atomic_json(self.folder / "plan.json", plan)
            self.plan_raw = self.snapshot("plan.json")
            self.plan = plan
        if self.config != config or any(error.startswith("config.json:") for error in self.errors):
            if self.config_raw != self.snapshot("config.json"):
                raise ValueError("The connection settings changed on disk. Reload before saving.")
            atomic_json(self.folder / "config.json", config)
            self.config_raw = self.snapshot("config.json")
            self.config = config
        self.errors.clear()

    def pause(self, paused):
        raw = self.snapshot("plan.json")
        plan = {**self.decode(raw), "paused": paused}
        if raw != self.snapshot("plan.json"):
            raise ValueError("The plan changed on disk. Retry Pause or Resume.")
        # Pausing is also allowed when editing a semantically invalid plan.
        if not paused:
            validate_plan(plan)
        atomic_json(self.folder / "plan.json", plan)
        self.reload()


class LauncherProcess:
    inspection_modes = {"--inspect-maintenance", "--inspect-battle"}
    modes = {None, "--once", "--dry-run"} | inspection_modes

    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.process = self.log = self.stop_file = self.log_path = None
        self.draft_folder = None
        self.last_exit = None
        self.run_id = None
        self.source = self.source_error = None
        try:
            self.source = launch_identity(runner_source(self.folder))
        except (OSError, RuntimeError, ValueError) as error:
            self.source_error = str(error)

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def start(self, argument=None, *, draft=None):
        if argument not in self.modes:
            raise ValueError("Unsupported launch option")
        if draft is not None and argument != "--dry-run":
            raise ValueError("Unsaved settings require a dry run")
        if self.running:
            raise ValueError("A launcher job is already running")
        if self.source_error:
            raise ValueError(f"{self.source_error} Reopen RTA after correcting the checkout.")
        if launcher_source_times() != LAUNCHER_AT_IMPORT:
            raise ValueError("The RTA launcher changed. Reopen it before starting a runner.")
        if launch_identity(runner_source(self.folder)) != self.source:
            raise ValueError("The RTA build changed. Reopen the launcher before starting a runner.")
        self.refresh()
        run_id = uuid.uuid4().hex
        work = self.folder / ".tmp"
        work.mkdir(exist_ok=True)
        self.stop_file = work / f"launcher-{run_id}.stop"
        self.log_path = work / "launcher-output.log"
        env = {**os.environ, "RTW_SWEEPER_STOP_FILE": str(self.stop_file), "PYTHONIOENCODING": "utf-8",
               "TEMP": str(work), "TMP": str(work), "RTA_RUN_ID": run_id,
               "RTA_LAUNCH_SOURCE": json.dumps(self.source)}
        arguments = [self.source["python"], "-u", str(self.folder / "sweeper.py")]
        if argument:
            arguments.append(argument)
        try:
            if draft is not None:
                self.draft_folder = tempfile.TemporaryDirectory(prefix="dry-run-", dir=work)
                plan, config = (Path(self.draft_folder.name) / name for name in ("plan.json", "config.json"))
                atomic_json(plan, draft[0])
                atomic_json(config, draft[1])
                arguments.extend(("--plan-file", str(plan), "--config-file", str(config)))
            self.log = self.log_path.open("w", encoding="utf-8")
            self.process = subprocess.Popen(arguments, cwd=self.folder, env=env,
                                            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, TypeError, ValueError):
            self.close_launch_files()
            raise
        self.run_id = run_id
        self.last_exit = None

    def owns_report(self, report):
        source = report.get("runner_source")
        return (self.run_id is not None and report.get("run_id") == self.run_id
                and isinstance(source, dict) and launch_identity(source) == self.source)

    def stop(self):
        if self.running:
            self.stop_file.touch()

    def close_launch_files(self):
        if self.log:
            self.log.close()
            self.log = None
        if self.draft_folder:
            self.draft_folder.cleanup()
            self.draft_folder = None

    def refresh(self):
        if self.process is not None and self.process.poll() is not None:
            self.last_exit = self.process.returncode
            self.process = None
            self.close_launch_files()
            if self.stop_file:
                self.stop_file.unlink(missing_ok=True)
        return self.last_exit
