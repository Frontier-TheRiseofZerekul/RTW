"""Launcher persistence and process controls shared with the console runner."""
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from control import atomic_json, validate_config, validate_plan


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
        self.folder = Path(folder)
        self.process = self.log = self.stop_file = self.log_path = None
        self.last_exit = None

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def start(self, argument=None):
        if argument not in self.modes:
            raise ValueError("Unsupported launch option")
        if self.running:
            raise ValueError("A launcher job is already running")
        self.refresh()
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        work = self.folder / ".tmp"
        work.mkdir(exist_ok=True)
        self.stop_file = work / f"launcher-{uuid.uuid4().hex}.stop"
        self.log_path = work / "launcher-output.log"
        self.log = self.log_path.open("w", encoding="utf-8")
        env = {**os.environ, "RTW_SWEEPER_STOP_FILE": str(self.stop_file), "PYTHONIOENCODING": "utf-8",
               "TEMP": str(work), "TMP": str(work)}
        arguments = [str(executable), "-u", str(self.folder / "sweeper.py")]
        if argument:
            arguments.append(argument)
        try:
            self.process = subprocess.Popen(arguments, cwd=self.folder, env=env,
                                            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            self.log.close()
            self.log = None
            raise
        self.last_exit = None

    def stop(self):
        if self.running:
            self.stop_file.touch()

    def refresh(self):
        if self.process is not None and self.process.poll() is not None:
            self.last_exit = self.process.returncode
            self.process = None
            if self.log:
                self.log.close()
                self.log = None
            if self.stop_file:
                self.stop_file.unlink(missing_ok=True)
        return self.last_exit
