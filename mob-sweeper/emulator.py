"""Finds an Android emulator running the game and controls it through ADB.

Works with any emulator that offers ADB. BlueStacks, LDPlayer, MuMu, Nox and MEmu are
found automatically; for anything else set adb_serial (and adb_path if needed) in config.json.
"""
import glob, os, re, shutil, struct, subprocess, sys
from time import perf_counter, perf_counter_ns
import cv2, numpy as np

# Where each emulator keeps its own adb, under an install folder on any drive.
ADB_FILES = {
    "BlueStacks": [r"BlueStacks_nxt\HD-Adb.exe", r"BlueStacks*\HD-Adb.exe", r"BlueStacks_nxt*\HD-Adb.exe"],
    "LDPlayer": [r"LDPlayer*\adb.exe", r"LDPlayer\LDPlayer*\adb.exe", r"leidian\LDPlayer*\adb.exe",
                 r"XuanZhi\LDPlayer*\adb.exe"],
    "MuMu": [r"Netease\MuMu*\nx_main\adb.exe", r"Netease\MuMu*\shell\adb.exe", r"Netease\MuMu*\nx_device\*\shell\adb.exe"],
    "Nox": [r"Nox\bin\nox_adb.exe", r"Nox\bin\adb.exe"],
    "MEmu": [r"Microvirt\MEmu\adb.exe"],
}
# Ports their first few instances listen on.
PORTS = {
    "BlueStacks": [5555, 5565, 5575, 5585, 5595],
    "LDPlayer": [5555, 5557, 5559, 5561],
    "MuMu": [16384, 16416, 16448, 7555],
    "Nox": [62001, 62025, 62026, 62027],
    "MEmu": [21503, 21513, 21523],
}


def bluestacks_ports():
    """BlueStacks writes each instance's real port in its settings file, and it can change."""
    out = []
    for base in (os.environ.get("ProgramData", r"C:\ProgramData"), *bluestacks_dirs()):
        for conf in glob.glob(os.path.join(base, "BlueStacks_nxt*", "bluestacks.conf")) + \
                glob.glob(os.path.join(base, "bluestacks.conf")):
            try:
                txt = open(conf, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            out += [int(p) for p in re.findall(r'adb_port="(\d+)"', txt)]
    return list(dict.fromkeys(out))


def bluestacks_dirs():
    """Install and data folders from the registry, for custom locations."""
    try:
        import winreg
    except ImportError:
        return []
    out = []
    for key in (r"SOFTWARE\BlueStacks_nxt", r"SOFTWARE\WOW6432Node\BlueStacks_nxt"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                for name in ("InstallDir", "DataDir", "UserDefinedDir"):
                    try:
                        out.append(str(winreg.QueryValueEx(k, name)[0]))
                    except OSError:
                        pass
        except OSError:
            pass
    return out


def find_adbs(given=""):
    """Every usable adb as (emulator name, path). The one named in config.json wins."""
    if given:
        if not os.path.exists(given):
            raise SystemExit(f"adb_path in config.json does not exist: {given}")
        return [("config.json", given)]
    out = [("BlueStacks", os.path.join(d, "HD-Adb.exe")) for d in bluestacks_dirs()]
    if os.name == "nt":
        for drive in "CDEFGHIJ":
            if not os.path.exists(drive + ":\\"):
                continue
            for name, pats in ADB_FILES.items():
                for base in ("Program Files", "Program Files (x86)", ""):
                    for p in pats:
                        out += [(name, f) for f in glob.glob(os.path.join(drive + ":\\", base, p))]
    elif sys.platform == "darwin":
        out.append(("BlueStacks", "/Applications/BlueStacks.app/Contents/MacOS/hd-adb"))
    out.append(("PATH", shutil.which("adb") or ""))
    try:
        import adbutils
        out.append(("bundled", adbutils.adb_path()))
    except Exception:
        pass
    seen, res = set(), []
    for n, p in out:
        k = os.path.normcase(p)
        if p and os.path.isfile(p) and k not in seen:
            seen.add(k)
            res.append((n, p))
    if not res:
        raise SystemExit("No ADB program found. Run install.bat again, or set adb_path in config.json.")
    return res


class Device:
    def __init__(self, cfg, log=print):
        self.package, self.display, self.capture_id = None, 0, None
        self.w = self.h = 0
        self.input_generation = 0
        port = cfg.get("adb_server_port")
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ValueError("adb_server_port must be an integer from 1 to 65535")
        self.server = ["-P", str(port)] if port is not None else []
        self.capture_mode = cfg.get("capture_mode", "png")
        self.raw_supported = self.capture_mode == "raw"
        self.connect(cfg, log)
        if cfg.get("display_id") is not None:
            self.display = cfg["display_id"]
        self.shot()
        ratio = self.w / self.h
        if abs(ratio - 16 / 9) > 0.03:
            log(f"Warning: the game picture is {self.w}x{self.h}. Set the emulator to a landscape 16:9 "
                "resolution such as 1920x1080 or 1600x900, or taps will miss.")

    # -- adb
    def run(self, *a, timeout=20):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run([self.adb, *self.server, *a], capture_output=True, timeout=timeout, creationflags=flags)

    def sh(self, cmd, timeout=20):
        return self.run("-s", self.serial, "exec-out", cmd, timeout=timeout).stdout

    def text(self, cmd):
        try:
            return self.sh(cmd).decode(errors="ignore")
        except subprocess.TimeoutExpired:
            return ""

    def devices(self):
        out = self.run("devices").stdout.decode(errors="ignore").splitlines()[1:]
        return [l.split()[0] for l in out if l.strip().endswith("device")]

    def connect(self, cfg, log):
        """Pick the emulator whose game is on screen; failing that, any that has the game."""
        ports = []
        if not cfg.get("adb_serial"):
            ports = bluestacks_ports()
            for known_ports in PORTS.values():
                ports += [port for port in known_ports if port not in ports]
        tried, holders = [], []
        adbs = find_adbs(cfg.get("adb_path", ""))
        # Keep to one adb: mixing versions makes them restart each other's server.
        for name, self.adb in adbs:
            try:
                if cfg.get("adb_serial"):
                    if ":" in cfg["adb_serial"]:
                        self.run("connect", cfg["adb_serial"], timeout=8)
                    found = [cfg["adb_serial"]]
                else:
                    for p in open_ports(ports):
                        try:
                            self.run("connect", f"127.0.0.1:{p}", timeout=6)
                        except subprocess.TimeoutExpired:
                            pass
                    found = self.devices()
            except (OSError, subprocess.TimeoutExpired):
                continue
            for self.serial in found:
                tried.append(self.serial)
                pkg, disp, front = self.game(cfg.get("package", ""))
                if pkg:
                    holders.append((front, self.adb, self.serial, pkg, disp))
            if holders:
                break
        if not holders:
            raise SystemExit(
                "Could not find the game.\n"
                f"  Emulators answering: {', '.join(dict.fromkeys(tried)) or 'none'}\n"
                "  1. Open your emulator and the game.\n"
                "  2. Turn on ADB in the emulator's settings (BlueStacks: Settings > Advanced > Android Debug Bridge).\n"
                "  3. If it still fails, set adb_serial in config.json, for example 127.0.0.1:5555.")
        holders.sort(key=lambda h: not h[0])
        if len([h for h in holders if h[0]]) > 1:
            log(f"The game is open in several emulators; using {holders[0][2]}. Set adb_serial to choose another.")
        _, self.adb, self.serial, self.package, self.display = holders[0]

    def game(self, want):
        """(package, display, is it in front) for the game on the current device."""
        names = re.findall(r"package:(\S+)", self.text("pm list packages"))
        if want:
            names = [n for n in names if n == want]
        else:
            names = [n for n in names if "lotr" in n.lower()]
        if not names:
            return None, 0, False
        cur = 0
        for line in self.text("dumpsys window displays").splitlines() + self.text("dumpsys window").splitlines():
            m = re.search(r"mDisplayId=(\d+)", line)
            if m:
                cur = int(m.group(1))
            if "mCurrentFocus" in line or "mFocusedApp" in line:
                for n in names:
                    if n in line:
                        return n, cur, True
        return names[0], 0, False

    # -- screen and touch. Positions are fractions of the picture, so any resolution works.
    def grab(self, cid, *, deadline=None):
        self.capture_transport_ms = self.capture_decode_ms = 0.0
        display = f" -d {cid}" if cid is not None else ""
        if self.raw_supported:
            im = self.read_capture("screencap" + display, self.decode_raw, deadline=deadline)
            if im is not None:
                return im
            # An older emulator may not provide the verified RGBA layout.
            self.raw_supported = False
        return self.read_capture("screencap -p" + display, self.decode_png, deadline=deadline)

    def read_capture(self, command, decode, *, deadline=None):
        timeout = 20 if deadline is None else min(20, deadline - perf_counter())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        start = perf_counter_ns()
        raw = self.sh(command) if deadline is None else self.sh(command, timeout=timeout)
        received = perf_counter_ns()
        im = decode(raw)
        self.capture_transport_ms += (received - start) / 1_000_000
        self.capture_decode_ms += (perf_counter_ns() - received) / 1_000_000
        return im

    @staticmethod
    def decode_png(raw):
        i = raw.find(b"\x89PNG")
        return cv2.imdecode(np.frombuffer(raw[i:], np.uint8), 1) if i >= 0 else None

    @staticmethod
    def decode_raw(raw):
        if len(raw) < 16:
            return None
        width, height, pixel_format, _ = struct.unpack_from("<IIII", raw)
        if not (0 < width <= 8192 and 0 < height <= 8192 and pixel_format == 1
                and len(raw) == 16 + width * height * 4):
            return None
        rgba = np.frombuffer(raw, np.uint8, offset=16).reshape(height, width, 4)
        return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)

    def capture_within(self, seconds):
        """Use the remaining workflow budget for the already selected capture display."""
        if self.capture_id is None:
            raise RuntimeError("The guest capture display has not been selected")
        return self.shot(deadline=perf_counter() + seconds)

    def shot(self, *, deadline=None):
        if self.capture_id is not None:
            if deadline is None:
                im = self.grab(self.capture_id[0])
            else:
                im = self.grab(self.capture_id[0], deadline=deadline)
        else:
            opts = [None]
            if self.display:
                ids = re.findall(r"Display (\d+)", self.text("dumpsys SurfaceFlinger --display-id"))
                opts = [str(self.display)] + ids + [None]
            for o in opts:
                im = self.grab(o)
                if im is not None and im.std() > 5:
                    self.capture_id = (o,)
                    break
            else:
                raise RuntimeError("could not take a screenshot over ADB")
        if im is None:
            raise RuntimeError("screenshot failed")
        self.h, self.w = im.shape[:2]
        return im

    def tap(self, x, y):
        d = f"-d {self.display} " if self.display else ""
        self.checked_input(f"input {d}tap {int(x * self.w)} {int(y * self.h)}")

    def swipe(self, a, b, ms=450):
        d = f"-d {self.display} " if self.display else ""
        self.checked_input(f"input {d}swipe {int(a[0]*self.w)} {int(a[1]*self.h)} {int(b[0]*self.w)} {int(b[1]*self.h)} {ms}")

    def checked_input(self, command):
        self.input_generation += 1
        result = self.run("-s", self.serial, "shell", command)
        if result.returncode or result.stderr.strip():
            error = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"Android input response could not be verified: {error or result.returncode}")


def open_ports(ports):
    """Only try ports something is listening on, so start-up is quick."""
    import socket
    out = []
    for p in ports:
        s = socket.socket()
        s.settimeout(0.25)
        try:
            if s.connect_ex(("127.0.0.1", p)) == 0:
                out.append(p)
        finally:
            s.close()
    return out
