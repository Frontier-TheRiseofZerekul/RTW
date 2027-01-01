"""Generic mob sweeper for LOTR: Rise to War style clients running in MuMu Player.

Reads the screen with text recognition and taps through ADB, so it does not use
your mouse. Works from what is on screen: any faction, level or commanders.

  python sweeper.py           run
  python sweeper.py --check   test the connection and screen reading, tap nothing

Settings: config.json (re-read while running). Progress: status.json, latest.jpg.
"""
import json, logging, os, re, subprocess, sys, time, traceback
import cv2, numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)
DEFAULTS = {
    "paused": False,
    "commanders": [],            # [] = every commander listed; or names, e.g. ["Kirun", "Witch-king"]
    "skip_commanders": [],       # never send these
    "max_level": 99,             # highest mob level to attack
    "min_level": 1,              # lowest level to drop to rather than sit idle
    "commander_max_level": {},   # {"Sunind": 30}: cap per commander
    "stop_at_commander_level": 50,
    "min_army_power": 2000,      # ignore nearly empty armies
    "min_power_percent": 60,     # rest a commander whose army falls below this % of its best
    "lower_level_after_defeat": True,
    "max_march_minutes": 20,     # march time as shown in game; longer only if nothing else is left
    "search_from_stationed_armies": True,
    "search_rings": 2,           # how far to look around the city: 0 to 3
    "spots_to_compare": 3,       # spots to check for a better level before settling
    "empty_spot_retry_minutes": 8,
    "report_check_minutes": 10,
    "lag_seconds": 0,            # raise if taps land before the game has loaded
    "adb_path": "", "adb_serial": "", "display_id": None,
    "package": "com.familia.lotr",
}


def load_config():
    cfg = dict(DEFAULTS)
    for _ in range(3):
        try:
            with open(P("config.json"), encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
            return cfg
        except FileNotFoundError:
            return cfg
        except ValueError:
            time.sleep(0.3)      # possibly mid-write
    return None                  # broken file: caller keeps the old settings


# ---------------------------------------------------------------- device
class AdbDevice:
    PORTS = (16384, 16416, 16448, 7555, 5555, 5557)

    def __init__(self, cfg):
        self.pkg, self.adb = cfg["package"], self._find_adb(cfg["adb_path"])
        self.serial = cfg["adb_serial"] or self._connect()
        self.display = cfg["display_id"] if cfg["display_id"] is not None else self._find_display()
        self.capture_id = None
        self.w = self.h = 0
        self.shot()

    @staticmethod
    def _find_adb(given):
        import shutil
        cands = [given, shutil.which("adb")]
        for drive in "CDEFG":
            for base in (r"Program Files\Netease", r"Program Files (x86)\Netease", "Netease"):
                for mm in ("MuMuPlayer", "MuMu Player 12", "MuMuPlayerGlobal-12.0", "MuMuPlayer-12.0"):
                    for sub in ("nx_main", "shell", r"nx_device\15.0\shell", r"nx_device\12.0\shell"):
                        cands.append(rf"{drive}:\{base}\{mm}\{sub}\adb.exe")
        for c in cands:
            if c and os.path.exists(c):
                return c
        raise SystemExit('adb.exe not found. Put its full path in config.json as "adb_path".')

    def run(self, *a, timeout=20):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run([self.adb, *a], capture_output=True, timeout=timeout, creationflags=flags)

    def sh(self, cmd, timeout=20):
        return self.run("-s", self.serial, "exec-out", cmd, timeout=timeout).stdout

    def _connect(self):
        found = []
        for port in self.PORTS:
            try:
                self.run("connect", f"127.0.0.1:{port}", timeout=6)
            except subprocess.TimeoutExpired:
                pass
        for line in self.run("devices").stdout.decode(errors="ignore").splitlines()[1:]:
            if line.strip().endswith("device"):
                found.append(line.split()[0])
        for s in found:
            self.serial = s
            if self.pkg.encode() in self.sh(f"pm list packages {self.pkg}"):
                return s
        raise SystemExit(f"Devices found: {found or 'none'}, but none has {self.pkg}. Is MuMu open, "
                         "and is ADB turned on in its settings?")

    def _find_display(self):
        """MuMu can run each app on its own display; find the one showing the game."""
        txt, cur = self.sh("dumpsys window displays").decode(errors="ignore"), 0
        for line in txt.splitlines():
            m = re.search(r"mDisplayId=(\d+)", line)
            if m:
                cur = int(m.group(1))
            if self.pkg in line and ("mCurrentFocus" in line or "mFocusedApp" in line):
                return cur
        return 0

    def _grab(self, cid):
        raw = self.sh("screencap -p" + (f" -d {cid}" if cid is not None else ""))
        i = raw.find(b"\x89PNG")
        return cv2.imdecode(np.frombuffer(raw[i:], np.uint8), 1) if i >= 0 else None

    def shot(self):
        if self.capture_id is None:
            opts = [None]
            if self.display:
                ids = re.findall(r"Display (\d+)", self.sh("dumpsys SurfaceFlinger --display-id").decode(errors="ignore"))
                opts = [str(self.display)] + ids + [None]
            for o in opts:
                im = self._grab(o)
                if im is not None and im.std() > 5:
                    self.capture_id = (o,)
                    break
            else:
                raise RuntimeError("could not take a screenshot of the game over ADB")
        im = self._grab(self.capture_id[0])
        if im is None:
            raise RuntimeError("screenshot failed")
        self.h, self.w = im.shape[:2]
        return im

    def tap(self, fx, fy):
        d = f"-d {self.display} " if self.display else ""
        self.sh(f"input {d}tap {int(fx * self.w)} {int(fy * self.h)}")

    def swipe(self, a, b, ms=450):
        d = f"-d {self.display} " if self.display else ""
        self.sh(f"input {d}swipe {int(a[0]*self.w)} {int(a[1]*self.h)} {int(b[0]*self.w)} {int(b[1]*self.h)} {ms}")


# ---------------------------------------------------------------- screen reading
# Positions were measured on a 1456x819 picture whose game area was x 18-1438, y 23-819.
fx = lambda x: (x - 18) / 1420
fy = lambda y: (y - 23) / 796
pt = lambda x, y: (fx(x), fy(y))
BACK, CASTLE, SEARCH, MOBS, REPORTS = pt(80, 55), pt(62, 165), pt(147, 153), pt(214, 80), pt(1396, 525)
MOB_TAB = pt(67, 181)
SL_LEFT, SL_RIGHT, MINUS, GO = pt(370, 437), pt(575, 437), pt(342, 437), pt(469, 535)
MOB, SWEEP, SEND, GROUND = pt(1022, 425), pt(1190, 424), pt(1358, 743), pt(760, 640)
ICONS = [pt(60, 366), pt(60, 445), pt(60, 525)]


class Reader:
    def __init__(self):
        logging.disable(logging.WARNING)
        from rapidocr import RapidOCR
        self.ocr = RapidOCR()

    def read(self, im, x0=18, y0=23, x1=1438, y1=819):
        """Text in a region as (text, x, y), in the 1456x819 measuring frame."""
        h, w = im.shape[:2]
        a, b = max(0, int(fx(x0) * w)), max(0, int(fy(y0) * h))
        c = im[b:int(fy(y1) * h), a:int(fx(x1) * w)]
        s = max(1.0, 1456 / w)
        if s > 1.05:
            c = cv2.resize(c, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
        else:
            s = 1.0
        r = self.ocr(c)
        if not r.txts:
            return []
        return [(t, (float(q[:, 0].mean()) / s + a) / w * 1420 + 18, (float(q[:, 1].mean()) / s + b) / h * 796 + 23)
                for q, t in zip(r.boxes, r.txts)]

    @staticmethod
    def num(t):
        d = re.sub(r"\D", "", t)
        return int(d) if d else None

    def screen(self, im):
        """Which screen is this?"""
        top = " ".join(t for t, _, _ in self.read(im, 100, 25, 1100, 95))
        if "Choose Army" in top:
            return "armies"
        if "Notification" in top:
            return "reports"
        low = " ".join(t for t, _, _ in self.read(im, 850, 790, 1300, 819))
        if re.search(r"ommander|arband|athom|tems", low):
            panel = " ".join(t for t, _, _ in self.read(im, 310, 210, 625, 345))
            if "wandering" in panel:
                return "search"
            return "other search" if re.search(r"Starting point|resource|Search for", panel) else "map"
        return "other"

    def panel(self, im):
        """Search panel: (level, start point, result i, result n). None for what is not shown."""
        lv = start = i = n = None
        for t, x, y in self.read(im, 312, 295, 625, 515):
            m = re.search(r"\(?(\d{1,4})\D{1,3}(\d{1,4})\)?\s*$", t) if "oint" in t else None
            if m:
                start = (int(m.group(1)), int(m.group(2)))
            elif "esult" in t:
                m = re.search(r"(\d+)\s*/\s*(\d+)", t)
                if m:
                    i, n = int(m.group(1)), int(m.group(2))
            elif 360 < y < 405 and re.fullmatch(r"\d{1,2}", t.strip()):
                lv = int(t)
        return lv, start, i, n

    def card(self, im):
        """Mob card: (level, coordinates), or None if it is not a mob."""
        txt = self.read(im, 480, 140, 890, 705)
        joined = " ".join(t for t, _, _ in txt)
        m = re.search(r"Lv\.?\s*(\d+)", joined)
        c = re.search(r"\((\d{1,4})\D{1,3}(\d{1,4})\)", joined)
        if "isappear" not in joined or not m or not c:
            return None
        return int(m.group(1)), (int(c.group(1)), int(c.group(2)))

    def armies(self, im):
        """Rows of Choose Army: name, level, stamina, power and y position."""
        txt, rows = self.read(im, 45, 110, 442, 800), []
        for t, x, y in txt:
            lead = re.match(r"^\s*(\d{1,2})\s+(?=[^\W\d])", t)
            name = re.sub(r"^\s*\d{1,2}\s+", "", t).strip()
            if x < 330 and len(re.findall(r"[^\W\d_]", name)) >= 3 and "ettlement" not in t and "army" not in t:
                if re.fullmatch(r"[IlⅠⅡⅢⅣⅤV1|]+", name):
                    continue                 # unit tier badge, not a commander
                row = {"name": name, "y": y, "level": int(lead.group(1)) if lead else None, "stamina": None, "power": None}
                for u, ux, uy in txt:
                    dy, v = uy - y, self.num(u)
                    if v is None:
                        continue
                    if 350 < ux < 430 and 20 < dy < 52 and v <= 999:
                        # the lightning bolt is sometimes read as a leading digit
                        row["stamina"] = v if v <= 200 else v % 100
                    elif 190 < ux < 320 and 20 < dy < 52:
                        row["power"] = v
                    elif ux < 100 and -8 < dy < 25 and v <= 99:
                        row["level"] = v
                rows.append(row)
        return rows

    def order(self, im):
        """After picking an army: (can send, march seconds, stamina cost)."""
        txt = self.read(im, 470, 500, 1438, 805)
        joined = " ".join(t for t, _, _ in txt)
        secs = cost = None
        for t, x, y in txt:
            m = re.search(r"(\d\d):(\d\d):(\d\d)", t)
            if m and y > 755:
                secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            m = re.match(r"^\D*(\d{1,3})\s*/\s*\d{1,3}$", t)
            if m and x > 920 and 715 < y < 760:
                cost = int(m.group(1))
        h, w = im.shape[:2]
        b = im[int(fy(700) * h):int(fy(725) * h), int(fx(1310) * w):int(fx(1405) * w)].reshape(-1, 3).mean(0)
        gold = b[2] > b[0] + 30          # gold = send, blue = target out of range
        return bool(gold and secs is not None and "outside" not in joined), secs, cost

    def timers(self, im):
        out = []
        for t, x, y in self.read(im, 85, 340, 215, 700):
            m = re.search(r"(\d\d):(\d\d):(\d\d)", t)
            if m:
                out.append(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
        return out

    def castle_icon(self, im):
        """True if the round button shows the castle (go home), False for the folded map."""
        h, w = im.shape[:2]
        c = im[int(fy(140) * h):int(fy(190) * h), int(fx(37) * w):int(fx(87) * w)]
        c = cv2.resize(cv2.cvtColor(c, cv2.COLOR_BGR2GRAY), (48, 48)).astype(np.float32)
        ref = cv2.imread(P("castle.png"), 0)
        return ref is None or float(cv2.matchTemplate(c, cv2.resize(ref, (48, 48)).astype(np.float32),
                                                       cv2.TM_CCOEFF_NORMED)[0][0]) > 0.6


# ---------------------------------------------------------------- bot
class Sweeper:
    def __init__(self, dev, reader, cfg, clock=time.time, sleep=time.sleep):
        self.d, self.r, self.cfg, self.now, self._sleep = dev, reader, cfg, clock, sleep
        self.used, self.empty, self.home = {}, {}, None
        self.cmd, self.caps, self.sent, self.log_lines = {}, {}, [], []
        self.lost = {"defeats": 0, "draws": 0}
        self.idle_since, self.idle_total, self.started = None, 0.0, clock()
        self.last_report, self.stuck, self.state = clock(), 0, "starting"
        self.anchor, self.top_seen = None, 0
        self.version = os.path.getmtime(os.path.abspath(__file__))

    # -- helpers
    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        self.log_lines = (self.log_lines + [line])[-80:]
        try:
            with open(P("sweeper.log"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass

    def wait(self, s):
        self._sleep(s + self.cfg["lag_seconds"])

    def tap(self, p, s=1.5):
        self.d.tap(*p)
        self.wait(s)

    def shot(self):
        im = self.d.shot()
        self.last_im = im
        return im

    def status(self, state=None):
        self.state = state or self.state
        t = self.now()
        idle = self.idle_total + (t - self.idle_since if self.idle_since else 0)
        hour = [s for s in self.sent if t - s[0] < 3600]
        lv = {}
        for s in self.sent:
            lv[str(s[2])] = lv.get(str(s[2]), 0) + 1
        data = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "state": self.state,
                "minutes_running": round((t - self.started) / 60, 1), "sweeps_total": len(self.sent),
                "sweeps_last_hour": len(hour), "sweeps_by_mob_level": lv,
                "minutes_ready_army_had_no_target": round(idle / 60, 1), **self.lost,
                "level_caps_after_defeat": self.caps, "commanders": self.cmd, "log": self.log_lines[-40:]}
        try:
            with open(P("status.tmp"), "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, ensure_ascii=False)
            os.replace(P("status.tmp"), P("status.json"))
            if getattr(self, "last_im", None) is not None:
                cv2.imwrite(P("latest.jpg"), self.last_im, [cv2.IMWRITE_JPEG_QUALITY, 70])
        except OSError:
            pass

    def to_map(self):
        for n in range(8):
            im = self.shot()
            s = self.r.screen(im)
            if s == "map":
                self.stuck = 0
                return im
            if s in ("search", "other search"):
                self.tap(pt(900, 560), 1)
            elif s in ("armies", "reports"):
                self.tap(BACK, 2)
            else:
                txt = self.r.read(im)
                allt = " ".join(t for t, _, _ in txt).lower()
                if re.search(r"network|connection|disconnected|reconnect", allt):
                    b = [(x, y) for t, x, y in txt if t.strip().lower() in ("ok", "confirm", "retry", "reconnect")]
                    if b:
                        self.log("Connection message: reconnecting")
                        self.tap(pt(*b[0]), 10)
                        continue
                if re.search(r"exit the game|purchase|buy|payment|password|log ?in", allt):
                    break                # never tap around on these
                if n < 4:
                    self.tap(BACK, 3)    # back arrow is top left on every full screen
                else:
                    self.wait(5)
        self.stuck += 1
        cv2.imwrite(P("stuck.jpg"), self.last_im)
        self.log("Unknown screen, saved as stuck.jpg. Waiting before trying again.")
        self.status("stuck")
        self.wait(min(120, 20 * self.stuck))
        return None

    # -- finding mobs
    def anchors(self):
        a = ["home"]
        if self.cfg["search_from_stationed_armies"]:
            a += ["army1", "army2", "army3"]
        for ring in range(1, int(self.cfg["search_rings"]) + 1):
            a += [f"{s}{ring}" for s in ("east", "west", "north", "south")]
        return a

    def go_anchor(self, a):
        im = self.to_map()
        if im is None:
            return False
        if a.startswith("army"):
            self.tap(ICONS[int(a[4]) - 1], 3)
            im = self.shot()
            txt = " ".join(t for t, _, _ in self.r.read(im, 1015, 130, 1365, 330))
            return len(re.findall(r"\d{1,4}[,.]\d{1,4}", txt)) >= 2    # army card shows two coordinates
        for _ in range(2):
            if self.r.castle_icon(im):
                self.tap(CASTLE, 3)
                break
            self.d.swipe(pt(700, 500), pt(1000, 350))      # step away so the button becomes the castle
            self.wait(1.5)
            im = self.shot()
        if a != "home":
            x, y = {"east": (-325, -130), "west": (325, 130), "north": (-325, 130), "south": (325, -130)}[a[:-1]]
            for _ in range(2 * int(a[-1])):
                self.d.swipe(pt(800 - x, 430 - y), pt(800 + x, 430 + y))
                self.wait(1.2)
        return True

    def open_search(self):
        for _ in range(2):
            self.tap(SEARCH, 2)
            self.tap(MOB_TAB, 1)             # it can open on the resources or camps tab
            self.tap(MOBS, 1.5)
            self.d.swipe(SL_LEFT, SL_RIGHT)
            self.wait(0.8)
            im = self.shot()
            if self.r.screen(im) == "search":
                return self.r.panel(im)[0]
            if self.to_map() is None:
                return None
        return None

    def probe(self, a, top):
        """Search around one spot from the highest level down. Returns (level, number of mobs) or None.
        Leaves the search panel open on the first result."""
        retry = self.cfg["empty_spot_retry_minutes"] * 60
        if not self.go_anchor(a):
            self.empty[(a, "all")] = self.now()
            return None
        lv = self.open_search()
        for _ in range(15):
            while lv is not None and (lv > top or self.now() - self.empty.get((a, lv), -1e9) < retry):
                new = self.step_down(lv)
                if new is None:
                    return None
                lv = new
            if lv is None or lv < self.cfg["min_level"]:
                return None
            self.tap(GO, 2)
            n = None
            for _ in range(3):
                n = self.r.panel(self.shot())[3]
                if n:
                    return lv, n
                self.wait(0.7)
            self.empty[(a, lv)] = self.now()
            lv = self.step_down(lv)
        return None

    def step_down(self, lv):
        """Press minus once. Returns the new level, or None at the bottom."""
        self.tap(MINUS, 0.5)
        new = self.r.panel(self.shot())[0]
        return new if new is not None and new < lv else None

    def find(self, allowed_max):
        """Yield (level, coordinates) with the mob's card open. Takes the top level straight away
        where it finds one; otherwise settles for the best of a few spots rather than search on
        while an army waits."""
        retry = self.cfg["empty_spot_retry_minutes"] * 60
        top, tried, skipped = min(allowed_max, self.cfg["max_level"]), set(), {}
        spots = [a for a in self.anchors() if self.now() - self.empty.get((a, "all"), -1e9) > retry]
        spots.sort(key=lambda a: a != self.anchor)
        best, looked = None, 0
        queue = list(spots)
        while queue or best:
            if best and (not queue or looked >= max(1, int(self.cfg["spots_to_compare"]))):
                a, lv = best[2], best[0]
                got = self.probe(a, lv)          # back to the best spot
                best, looked = None, 0
                if got is None:
                    continue
            else:
                a = queue.pop(0)
                got = self.probe(a, top)
                looked += 1
                if got:
                    self.log(f"{a}: {got[1]} mob(s) at level {got[0]}")
                    if best is None or (got[0], got[1]) > best[:2]:
                        best = (got[0], got[1], a)
                    if not (got[0] >= self.top_seen and best[2] == a):
                        continue                 # compare with another spot first
                    best = None
                else:
                    self.log(f"{a}: nothing in reach")
                    continue
            lv, n = got
            self.top_seen = max(self.top_seen, lv)
            fresh = False
            for k in range(n):
                self.tap(MOB, 1.5)
                c = self.r.card(self.shot())
                if c and c[1] not in tried and self.now() > self.used.get(c[1], 0):
                    fresh = True
                    tried.add(c[1])
                    self.anchor = a
                    yield c
                if k + 1 < n:                    # step to the next result
                    if self.probe(a, lv) is None:
                        break
                    for _ in range(k + 1):
                        self.tap(GO, 2)
            if not fresh:
                self.empty[(a, lv)] = self.now()
                queue.insert(0, a)               # same spot, next level down
                skipped[a] = skipped.get(a, 0) + 1
                if skipped[a] > 10:
                    queue.pop(0)

    # -- choosing and sending
    def note(self, row):
        c = self.cmd.setdefault(row["name"], {"best_power": 0, "sweeps": 0})
        c.update(stamina=row["stamina"], power=row["power"], seen=time.strftime("%H:%M:%S"))
        if row["level"]:
            c["level"] = row["level"]
        c["best_power"] = max(c["best_power"], row["power"] or 0)
        c["resting"] = ""

    def usable(self, row, mob_level, cost=10):
        n, cfg = row["name"], self.cfg
        same = lambda a: a.lower() == n.lower()
        if cfg["commanders"] and not any(map(same, cfg["commanders"])):
            return False
        if any(map(same, cfg["skip_commanders"])):
            return False
        if row["stamina"] is None or row["power"] is None:
            return False
        self.note(row)
        c, why = self.cmd[n], ""
        cap = min([v for k, v in cfg["commander_max_level"].items() if same(k)] + [self.caps.get(n, 99)])
        if row["stamina"] < cost:
            why = "low stamina"
        elif (row["level"] or 0) >= cfg["stop_at_commander_level"]:
            why = "reached the level limit"
        elif row["power"] < cfg["min_army_power"]:
            why = "army too small"
        elif row["power"] < c["best_power"] * cfg["min_power_percent"] / 100:
            why = "needs more troops"
        elif mob_level > cap:
            why = f"capped at level {cap} mobs"
        c["resting"] = why
        return not why

    def try_send(self, mob):
        """Mob card is open. Returns 'sent', 'range' (out of reach), 'busy' (nobody free) or 'error'."""
        level, where = mob
        self.tap(SWEEP, 3)
        im = self.shot()
        if self.r.screen(im) != "armies":
            self.to_map()
            return "error"
        best, blocked, any_usable = None, 0, 0
        for page in range(2):
            rows = [r for r in self.r.armies(im) if r["y"] < 640]
            for row in rows:
                if not self.usable(row, level):
                    continue
                any_usable += 1
                self.tap(pt(243, row["y"] + 75), 1.5)
                ok, secs, cost = self.r.order(self.shot())
                if not ok:
                    blocked += 1
                elif cost and row["stamina"] < cost:
                    self.cmd[row["name"]]["resting"] = "low stamina"
                elif best is None or secs < best[1]:
                    best = (row["name"], secs, page)
            if best or len(rows) < 3:
                break
            self.d.swipe(pt(243, 640), pt(243, 200))
            self.wait(1.5)
            im = self.shot()
        if best is None:
            self.tap(BACK, 2)
            return "range" if blocked else "busy"
        name, secs, _ = best
        if secs > self.cfg["max_march_minutes"] * 60 and not getattr(self, "allow_far", False):
            self.tap(BACK, 2)
            return "far"
        # select it again and confirm the highlighted army is the intended one before sending
        im = self.shot()
        row = next((r for r in self.r.armies(im) if r["name"] == name), None)
        if row is None:
            self.log("The army list changed while choosing; not sending")
            self.tap(BACK, 2)
            return "error"
        self.tap(pt(243, row["y"] + 75), 1.5)
        im = self.shot()
        ok, secs2, _ = self.r.order(im)
        if not ok or abs(secs2 - secs) > 30 or not self.highlighted(im, row["y"]):
            self.log(f"Could not confirm {name} was selected; not sending")
            self.tap(BACK, 2)
            return "error"
        self.tap(SEND, 3)
        if self.r.screen(self.shot()) == "armies":
            self.tap(BACK, 2)
            return "error"
        self.sent.append((self.now(), name, level, where))
        self.cmd[name]["sweeps"] += 1
        self.cmd[name]["stamina"] -= 10
        self.log(f"{name} -> level {level} mob at {where}, march {secs // 60}:{secs % 60:02d}, "
                 f"stamina {row['stamina']}")
        return "sent"

    @staticmethod
    def highlighted(im, y):
        """The chosen row has a bright cream border along its left edge."""
        h, w = im.shape[:2]
        c = im[int(fy(y + 20) * h):int(fy(y + 130) * h), max(0, int(fx(44) * w)):int(fx(53) * w)]
        return c.size > 0 and float(c.mean(axis=2).max(axis=1).mean()) > 150

    # -- battle reports
    def check_reports(self):
        every, self.last_report = (self.now() - self.last_report) / 60 + 1, self.now()
        if self.to_map() is None:
            return
        self.tap(REPORTS, 5)
        im = self.shot()
        if self.r.screen(im) != "reports":
            self.to_map()
            return
        rows = self.r.read(im, 80, 150, 442, 640)
        for t, x, y in rows:
            word = t.strip().lower()
            if word not in ("defeat", "draw"):
                continue
            age = " ".join(u for u, ux, uy in rows if abs(uy - y) < 14 and ux > 300).lower()
            m = re.search(r"(\d+)\s*m", age)
            if not ("now" in age or (m and int(m.group(1)) <= every)):
                continue
            self.lost["defeats" if word == "defeat" else "draws"] += 1
            self.tap(pt(260, y + 20), 2)
            txt = self.r.read(self.shot(), 480, 330, 1400, 385)
            name = " ".join(u for u, ux, _ in txt if ux < 850 and not re.fullmatch(r"\d+", u))
            name = re.sub(r"^\s*\d+\s*", "", name).strip()
            lvs = [int(u) for u, ux, _ in txt if ux > 1050 and re.fullmatch(r"\d+", u)]
            self.log(f"{word.capitalize()}: {name or 'unknown'} against level {lvs[0] if lvs else '?'}")
            if word == "defeat" and name and lvs and self.cfg["lower_level_after_defeat"]:
                self.caps[name] = min(self.caps.get(name, 99), lvs[0] - 1)
        self.to_map()

    # -- main loop
    def reload(self):
        cfg = load_config()
        if cfg is not None:
            self.cfg, self.bad_cfg = cfg, False
        elif not getattr(self, "bad_cfg", False):
            self.bad_cfg = True
            self.log("config.json has a mistake in it; keeping the previous settings")

    def updated(self):
        return os.path.getmtime(os.path.abspath(__file__)) != self.version

    def cycle(self):
        self.reload()
        if self.cfg["paused"]:
            self.status("paused")
            self._sleep(10)
            return
        if self.now() - self.last_report > self.cfg["report_check_minutes"] * 60:
            self.check_reports()
        self.status("looking for a mob")
        outcome = None
        for mob in self.find(self.cfg["max_level"]):
            outcome = self.try_send(mob)
            self.reload()
            if self.cfg["paused"]:
                return
            if outcome == "busy":
                # The target is ready and centred. Hold it until an army is free.
                caps = any("capped" in c.get("resting", "") for c in self.cmd.values())
                if caps:
                    low = min(self.caps.values(), default=self.cfg["max_level"])
                    if mob[0] > low:
                        continue
                self.hold(mob)
                return
            if outcome == "sent":
                self.used[mob[1]] = self.now() + 1800
                self.mark_idle(False)
                self.allow_far = False
                self.status("sent")
                return
            if outcome in ("range", "far"):
                self.used[mob[1]] = self.now() + (7200 if outcome == "range" else 300)
                self.mark_idle(True)
            self.status()
        self.allow_far = outcome == "far"
        if not self.allow_far:
            self.log("No reachable mobs at the allowed levels right now. Trying again in a minute.")
            self.status("no mobs in reach")
            self._sleep(60)

    def mark_idle(self, idle):
        if idle and self.idle_since is None:
            self.idle_since = self.now()
        elif not idle and self.idle_since is not None:
            self.idle_total += self.now() - self.idle_since
            self.idle_since = None

    def hold(self, mob):
        self.mark_idle(False)
        resting = {n: c["resting"] for n, c in self.cmd.items() if c.get("resting")}
        self.log(f"Level {mob[0]} target ready at {mob[1]}; waiting for an army. " +
                 (f"Resting: {resting}" if resting else ""))
        end = self.now() + 900
        while self.now() < end:
            self.reload()
            if self.cfg["paused"] or self.updated():
                return
            im = self.to_map()
            if im is None:
                return
            t = self.r.timers(im)
            self.status("target ready, waiting for an army")
            if not t and all(c.get("resting") for c in self.cmd.values()):
                nap = 120                    # everyone is out of stamina or troops
            else:
                nap = max(2, min(45, min(t, default=10)))
            while nap > 0:                   # in short steps, so pausing takes effect quickly
                self._sleep(min(5, nap))
                nap -= 5
                self.reload()
                if self.cfg["paused"]:
                    return
            if self.now() - self.last_report > self.cfg["report_check_minutes"] * 60:
                return
            self.tap(MOB_CENTRED, 2)
            c = self.r.card(self.shot())
            if not c or c[1] != mob[1]:
                return                       # mob gone or view moved: search again
            out = self.try_send(mob)
            if out == "sent":
                self.used[mob[1]] = self.now() + 1800
                self.status("sent")
                return
            if out != "busy":
                return

    def run(self):
        self.log("Started. Press Ctrl+C here to stop, or set paused to true in config.json.")
        fails = 0
        while True:
            try:
                if self.updated():
                    self._sleep(3)
                    self.log("sweeper.py was updated; restarting")
                    sys.exit(3)          # start.bat starts it again
                self.cycle()
                fails = 0
            except KeyboardInterrupt:
                self.log("Stopped.")
                self.status("stopped")
                return
            except Exception as e:
                fails += 1
                self.log(f"Problem: {e!r}")
                with open(P("errors.log"), "a", encoding="utf-8") as f:
                    f.write(traceback.format_exc() + "\n")
                self.status("error, retrying")
                self._sleep(min(120, 5 * fails))


MOB_CENTRED = pt(945, 425)      # backing out of Choose Army leaves the mob here


def check(dev, r):
    im = dev.shot()
    cv2.imwrite(P("check.jpg"), im)
    info = {"adb": dev.adb, "device": dev.serial, "display": dev.display, "capture": dev.capture_id,
            "picture": [dev.w, dev.h], "screen": r.screen(im), "timers": r.timers(im),
            "text": [t for t, _, _ in r.read(im)]}
    with open(P("check.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, indent=1, ensure_ascii=False)
    print(json.dumps({k: v for k, v in info.items() if k != "text"}, indent=1))
    print("OK: the game map was recognised." if info["screen"] == "map" else
          "The game map was not recognised. Open the game on the world map and run this again.")


if __name__ == "__main__":
    cfg = load_config()
    if cfg is None:
        raise SystemExit("config.json has a mistake in it (often a missing comma or quote).")
    print("Connecting to MuMu and loading text recognition...", flush=True)
    dev, reader = AdbDevice(cfg), Reader()
    check(dev, reader) if "--check" in sys.argv else Sweeper(dev, reader, cfg).run()
