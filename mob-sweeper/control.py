"""Local plan validation, atomic storage, and single-runner locking."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


RUNNER_FILES = ("capture_transport.py", "control.py", "decision_evidence.py", "emulator.py", "fort_live.py", "forts.py", "maintenance.py", "maintenance_flow.py",
                  "maintenance_live.py", "maintenance_ui.py", "navigation.py", "observer_feed.py",
                  "overnight_telemetry.py", "policy.py", "sweeper.py",
                  "troop_catalog.py", "troop_catalog.test5.json", "troop_ratios.py", "troop_roster.py",
                  "window_capture.py")


def runner_source_times(folder):
    stamps = []
    for filename in RUNNER_FILES:
        stat = (folder / filename).stat()
        stamps.append((stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
    return stamps


def console_python():
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    return str(executable)


def launch_identity(source):
    return {key: source.get(key) for key in ("git_revision", "source_sha256", "checkout", "python")}


def git_read(folder, *arguments):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        return subprocess.run(("git", "--no-optional-locks", *arguments), cwd=folder, env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Timed out verifying the RTA Git checkout") from error


def runner_source(folder, expected_revision=None, *, verify_origin=False):
    """Identify the loaded source and reject a dirty or superseded tracked checkout."""
    folder = Path(folder).resolve()
    source = hashlib.sha256()
    for filename in RUNNER_FILES:
        source.update(filename.encode() + b"\0" + hashlib.sha256((folder / filename).read_bytes()).digest())
    revision = upstream = advertised = None
    if (folder / ".git").exists() or (folder.parent / ".git").exists():
        head = git_read(folder, "rev-parse", "--verify", "HEAD")
        status = git_read(folder, "status", "--porcelain", "--untracked-files=no", "--", ".")
        if head.returncode or status.returncode:
            raise ValueError("Could not verify the RTA Git checkout")
        if status.stdout.strip():
            raise ValueError("RTA checkout has uncommitted changes. Start from the tested revision.")
        revision = head.stdout.strip()
        local = git_read(folder, "rev-parse", "--verify", "refs/heads/RTA")
        if not local.returncode and local.stdout.strip() != revision:
            if git_read(folder, "merge-base", "--is-ancestor", local.stdout.strip(), revision).returncode:
                raise ValueError("RTA checkout is behind or diverged from the local RTA branch.")
        remote = git_read(folder, "rev-parse", "--verify", "refs/remotes/origin/RTA")
        if not remote.returncode:
            upstream = remote.stdout.strip()
            if upstream != revision and git_read(folder, "merge-base", "--is-ancestor", upstream, revision).returncode:
                raise ValueError("RTA checkout is behind or diverged from the fetched origin/RTA. Update before starting.")
        if verify_origin:
            result = git_read(folder, "ls-remote", "--exit-code", "--heads", "origin", "RTA")
            fields = result.stdout.split()
            if (result.returncode or len(fields) != 2 or fields[1] != "refs/heads/RTA"
                    or len(fields[0]) != 40 or any(char not in "0123456789abcdef" for char in fields[0])):
                raise ValueError("Could not verify the published RTA revision before connecting to the game")
            advertised = fields[0]
            if advertised != revision and git_read(folder, "merge-base", "--is-ancestor", advertised, revision).returncode:
                raise ValueError("Published RTA is newer or diverged from this checkout. Update before starting.")
    if expected_revision is not None and revision != expected_revision.lower():
        raise ValueError("The current RTA revision does not match the requested tested revision")
    return {"git_revision": revision, "fetched_origin_rta": upstream, "verified_origin_rta": advertised,
            "source_sha256": source.hexdigest(),
            "checkout": str(folder), "python": console_python()}


def update_checkout():
    folder = Path(__file__).resolve().parent
    with runner_lock(folder / "runner.lock"):
        subprocess.run(("git", "pull", "--ff-only"), cwd=folder, check=True)
        subprocess.run((sys.executable, "-m", "pip", "install", "-r", "requirements.txt"), cwd=folder, check=True)


DEFAULT_CONFIG = {
    "search_from_stationed_armies": False,
    "search_rings": 0,
    "spots_to_compare": 3,
    "empty_spot_retry_minutes": 8,
    "report_check_minutes": 10,
    "lag_seconds": 0,
    "shared_order_ocr": True,
    "ocr_threads": 4,
    "adb_path": "", "adb_serial": "", "adb_server_port": None, "display_id": None, "package": "",
}


class ControlChanged(Exception):
    """The plan was changed or paused before an action."""


class InputNotInvoked(ControlChanged):
    """The input guard rejected an action before the device operation began."""


class ObserverUnavailable(InputNotInvoked):
    """Required observer evidence was unavailable before sending an input."""


def atomic_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary_path = tempfile.mkstemp(prefix="sweeper-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=1, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


@contextlib.contextmanager
def runner_lock(path, *, existing=False):
    # Keep the lock file in place. The OS releases the byte lock when the process dies.
    with open(path, "r+b" if existing else "a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if not lock.tell():
            if existing:
                raise ValueError("The existing runner.lock has not been initialized")
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("A sweeper already owns this folder's runner lock") from error
        if existing and not os.path.samestat(os.fstat(lock.fileno()), os.stat(path, follow_symlinks=False)):
            raise ValueError("The existing runner.lock changed while it was being acquired")
        yield lock


def fields(value, allowed, label):
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError(f"{label} must be an object with only documented fields")


def integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer from {minimum} to {maximum}")


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")


def validate_plan(value):
    from forts import validate_forts
    from policy import check_policy
    from maintenance import validate_maintenance
    fields(value, {"plan_id", "session_id", "paused", "scan", "outfit", "sweep",
                   "selection", "safety", "scoring", "caps", "refill", "apothecary", "troops", "training",
                   "recall_speedups", "levy", "local_search_radius", "forts"}, "plan")
    if "plan_id" in value:
        text(value["plan_id"], "plan_id")
    radius = value.get("local_search_radius", 0)
    if type(radius) is not int or radius < 0:
        raise ValueError("local_search_radius must be a nonnegative integer in map units")
    for key in ("paused", "scan"):
        if key in value and type(value[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    for key in ("outfit", "sweep"):
        jobs = value.get(key, [])
        if not isinstance(jobs, list):
            raise ValueError(f"{key} must be an array")
        seen = set()
        for row in jobs:
            check_row(row, key)
            name = row["commander"].strip().casefold()
            if name in seen:
                raise ValueError(f"{key} lists {row['commander']} more than once")
            seen.add(name)
    if (value.get("scan") or value.get("outfit")) and not value.get("plan_id"):
        raise ValueError("scan and outfit require a plan_id")
    check_policy(value, check_row)
    validate_maintenance(value)
    validate_forts(value.get("forts", {}))
    return value


def check_row(row, key):
    bounds = {
        "min_level": (1, 99),
        "max_level": (1, 99),
        "min_stamina": (0, 200),
        "min_power": (0, 1_000_000_000),
        "min_troops": (1, 1_000_000),
        "max_march_minutes": (1, 1440),
    }
    allowed = ({"commander", "units"} if key == "outfit"
               else {"commander", "avoid", "mob_include", "mob_exclude", "allowed_difficulties", "difficulty_mode", *bounds})
    fields(row, allowed, f"{key} entry")
    text(row.get("commander"), "commander")
    if key == "outfit":
        units = row.get("units")
        if not isinstance(units, dict) or not units:
            raise ValueError("outfit units must be a nonempty object")
        for name, count in units.items():
            text(name, "unit name")
            integer(count, 0, 1_000_000, f"count for {name}")
        return
    for name, (minimum, maximum) in bounds.items():
        if name in row:
            integer(row[name], minimum, maximum, name)
    if row.get("min_level", 1) > row.get("max_level", 99):
        raise ValueError("min_level exceeds max_level")
    for key in ("avoid", "mob_include", "mob_exclude"):
        names = row.get(key, [])
        if not isinstance(names, list):
            raise ValueError(f"{key} must be an array")
        for name in names:
            text(name, "mob name")


def read_object(path, default, *, required=False):
    try:
        with open(path, encoding="utf-8-sig") as stream:
            value = json.load(stream)
    except FileNotFoundError:
        if required:
            raise
        return default
    if not isinstance(value, dict):
        raise ValueError(f"{os.path.basename(path)} must contain a JSON object")
    return value


ACTION_LABELS = {
    "sweep": "Sweep", "outfit": "Legacy equip", "refill": "Automatic equip / refill",
    "heal": "Apothecary", "training": "Barracks", "levy": "Gold Levy",
    "owned_speedup": "Treatment speedups", "recall_speedup": "Return speedups",
    "forts": "Fort staging",
}


def reported_actions(report):
    actions = report.get("actions") or {}
    forts = report.get("forts")
    if "forts" in actions or not isinstance(forts, dict):
        return actions
    configured = forts.get("enabled") is True
    supported = forts.get("transfer_adapter") == "available"
    if not configured:
        state, reason = "Disabled", "Fort staging is disabled in the effective plan"
    elif forts.get("transfer_adapter") == "unavailable":
        state, reason = "Unavailable", "Commander transfers are unavailable in this runner"
    else:
        state, reason = "Unknown", "The runner has not reported commander transfer readiness"
    subjects = {}
    catalog = forts.get("catalog") or {}
    revision = report.get("effective_plan_revision")
    if revision and isinstance(catalog, dict) and catalog.get("revision") == revision and catalog.get("state"):
        subjects["Native land list"] = catalog["state"]
    return {**actions, "forts": {"configured": configured, "supported": supported,
                                  "state": state, "reason": reason, "subjects": subjects}}


def action_status_lines(report):
    actions = reported_actions(report)
    for kind, label in ACTION_LABELS.items():
        if entry := actions.get(kind):
            yield f"{label} · {entry['state']} · {entry['reason']}"
            for subject, reason in entry.get("subjects", {}).items():
                yield f"  {subject} · {reason}"


def validate_config(config):
    bounds = {"search_rings": (0, 3), "spots_to_compare": (1, 100),
              "empty_spot_retry_minutes": (1, 1440), "report_check_minutes": (1, 1440),
              "adb_server_port": (1, 65535), "display_id": (0, 1_000_000), "ocr_threads": (0, 16)}
    optional = {"adb_server_port", "display_id"}
    fields(config, {*bounds, "search_from_stationed_armies", "lag_seconds", "adb_path", "adb_serial",
                    "package", "capture_mode", "ocr_width", "shared_order_ocr"}, "connection settings")
    for key, (minimum, maximum) in bounds.items():
        if key in config and not (key in optional and config[key] is None):
            integer(config[key], minimum, maximum, key)
    for key in ("search_from_stationed_armies", "shared_order_ocr"):
        if key in config and type(config[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    lag = config.get("lag_seconds", 0)
    if type(lag) not in (int, float) or not 0 <= lag <= 60:
        raise ValueError("lag_seconds must be between 0 and 60")
    for key in ("adb_path", "adb_serial", "package"):
        if key in config and not isinstance(config[key], str):
            raise ValueError(f"{key} must be text")
    if config.get("capture_mode", "png") not in ("png", "raw"):
        raise ValueError("capture_mode must be png or raw")
    if config.get("ocr_width") is not None:
        integer(config["ocr_width"], 1280, 3840, "ocr_width")
    return config
