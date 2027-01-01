"""Carries out a sweeping plan in LOTR: Rise to War style clients on an Android emulator.

It makes no choices of its own about commanders, troops or mob levels. Those come from plan.json,
written by Claude (or by hand). With no plan it waits. It reads the screen with text recognition
and taps through ADB, so your mouse stays free.

  python sweeper.py           run
  python sweeper.py --check   test the connection and screen reading, tap nothing

plan.json      what to do; re-read while running
config.json    how to connect and search
report.json    what happened, and what the armies look like now
commands.json  optional one-off taps and screenshots (answers go to results.json)
"""
import json, logging, os, re, sys, time, traceback, unicodedata
import cv2, numpy as np
from emulator import Device

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)
CONFIG = {
    "search_from_stationed_armies": True,
    "search_rings": 2,           # how far to look around the city: 0 to 3
    "spots_to_compare": 3,       # spots to check for a better level before settling
    "empty_spot_retry_minutes": 8,
    "report_check_minutes": 10,
    "lag_seconds": 0,            # raise if taps land before the game has loaded
    "adb_path": "", "adb_serial": "", "display_id": None, "package": "",
}
# One entry of plan["sweep"]
RULE = {"min_level": 1, "max_level": 99, "min_stamina": 10, "min_power": 0, "max_march_minutes": 60, "avoid": []}


def read_json(name):
    """(data, ok). Missing file gives (None, True); a broken one (None, False)."""
    for _ in range(3):
        try:
            with open(P(name), encoding="utf-8-sig") as f:
                return json.load(f), True
        except FileNotFoundError:
            return None, True
        except ValueError:
            time.sleep(0.3)      # possibly mid-write
    return None, False


def write_json(name, data):
    with open(P(name + ".tmp"), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(P(name + ".tmp"), P(name))


def load_config():
    data, ok = read_json("config.json")
    return {**CONFIG, **(data or {})} if ok else None


def plain(t):
    """Lower case without accents, so Mümakil equals Mumakil."""
    return "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c)).lower().strip()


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
        box = (x0, y0, x1, y1)
        # text in very thin strips can be missed, so read a larger area and keep what is inside the box
        px, py = max(0, 320 - (x1 - x0)) / 2, max(0, 170 - (y1 - y0)) / 2
        if px or py:
            wide = self._read(im, max(18, x0 - px), max(23, y0 - py), min(1438, x1 + px), min(819, y1 + py))
            wide = [o for o in wide if box[0] <= o[1] <= box[2] and box[1] <= o[2] <= box[3]]
            if wide:
                return wide
        return self._read(im, *box)

    def _read(self, im, x0, y0, x1, y1):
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
        """Mob card: (level, coordinates, name), or None if it is not a mob."""
        txt = self.read(im, 480, 140, 890, 705)
        joined = " ".join(t for t, _, _ in txt)
        m = re.search(r"Lv\.?\s*(\d+)", joined)
        c = re.search(r"\((\d{1,4})\D{1,3}(\d{1,4})\)", joined)
        if "isappear" not in joined or not m or not c:
            return None
        name = " ".join(t for t, _, y in txt if 185 < y < 222)
        return int(m.group(1)), (int(c.group(1)), int(c.group(2))), name

    def find_text(self, im, pattern, box=(18, 23, 1438, 819)):
        """Position of the first text matching the pattern, or None."""
        for t, x, y in self.read(im, *box):
            if re.search(pattern, t.strip()):
                return x, y
        return None

    def outfit(self, im):
        """Outfit screen: (slots, command used, command limit). A slot is (row, count, most allowed)."""
        txt, slots, used, cap = self.read(im, 340, 60, 1300, 360), [], None, None
        for t, x, y in txt:
            m = re.search(r"([\d,\.]+)\s*/\s*([\d,\.]+)", t)
            if not m:
                continue
            a, b = self.num(m.group(1)), self.num(m.group(2))
            while a and b and a > b and a >= 10:  # the unit icon can be read as a leading digit
                a = int(str(a)[1:])
            if x > 1000:
                used, cap = a, b
            else:
                row = min(range(3), key=lambda r: abs(y - (114, 214, 315)[r]))
                slots.append((row, a, b))
        return sorted(slots), used, cap

    def reserves(self, im):
        """Units along the bottom of the Outfit screen: {name: number in reserve}."""
        txt, out = self.read(im, 90, 735, 1290, 800), {}
        for t, x, y in txt:
            if y < 770 and len(re.findall(r"[^\W\d_]", t)) > 3 and 130 < x < 1150:
                n = [self.num(re.sub(r"^\D+", "", u)) for u, ux, uy in txt if uy > 772 and abs(ux - x) < 60]
                if n and n[0] is not None:
                    out[t.strip()] = n[0]
        return out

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
FRAME = (1280, 720)              # coordinate frame for commands.json
SLOTS = [(158, 372, 545), (258, 515, 688), (358, 765, 937)]    # outfit sliders: y, left end, right end
OUTFIT, CONFIRM, CARD_CLOSE = pt(1351, 728), pt(1348, 720), pt(1368, 128)
NEVER = r"exit the game|purchase|buy now|payment|password|log ?in"


class Sweeper:
    def __init__(self, dev, reader, cfg, clock=time.time, sleep=time.sleep):
        self.d, self.r, self.cfg, self.now, self._sleep = dev, reader, cfg, clock, sleep
        self.used, self.empty, self.plan, self.low = {}, {}, {}, 1
        self.cmd, self.sent, self.log_lines, self.results = {}, [], [], []
        self.idle_since, self.idle_total, self.started = None, 0.0, clock()
        self.last_report, self.stuck, self.state = clock(), 0, "starting"
        self.anchor, self.top_seen, self.last_im, self.bad = None, 0, None, set()
        self.version = self.file_times()
        st, _ = read_json("state.json")
        self.st = {"outfit": {}, "armies": {}, "reserves": {}, "last_command": None, **(st or {})}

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
        self.last_im = self.d.shot()
        return self.last_im

    def save_state(self):
        try:
            write_json("state.json", self.st)
        except OSError:
            pass

    def report(self, state=None):
        """Facts only: what was done and what the armies look like. Decisions are made elsewhere."""
        self.state = state or self.state
        t = self.now()
        idle = self.idle_total + (t - self.idle_since if self.idle_since else 0)
        lv = {}
        for s in self.sent:
            lv[str(s[2])] = lv.get(str(s[2]), 0) + 1
        data = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "state": self.state,
                "plan_id": self.plan.get("plan_id"), "minutes_running": round((t - self.started) / 60, 1),
                "sweeps_total": len(self.sent), "sweeps_last_hour": len([s for s in self.sent if t - s[0] < 3600]),
                "sweeps_by_mob_level": lv, "minutes_ready_army_had_no_target": round(idle / 60, 1),
                "lost_or_drawn": self.results[-20:], "sweeping": self.cmd,
                "outfit_results": self.st["outfit"].get(str(self.plan.get("plan_id")), {}),
                "armies_last_scan": self.st["armies"], "reserves_last_scan": self.st["reserves"],
                "scanned": self.st.get("scanned"), "emulator": getattr(self.d, "serial", None),
                "log": self.log_lines[-40:]}
        try:
            write_json("report.json", data)
            if self.last_im is not None:
                cv2.imwrite(P("latest.jpg"), self.last_im, [cv2.IMWRITE_JPEG_QUALITY, 70])
        except OSError:
            pass

    @staticmethod
    def file_times():
        here = os.path.dirname(os.path.abspath(__file__))
        return [os.path.getmtime(os.path.join(here, n)) for n in ("sweeper.py", "emulator.py")]

    def updated(self):
        return self.file_times() != self.version

    def reload(self):
        for name, attr in (("config.json", "cfg"), ("plan.json", "plan")):
            data, ok = read_json(name)
            if ok:
                self.bad.discard(name)
                setattr(self, attr, {**CONFIG, **(data or {})} if attr == "cfg" else (data or {}))
            elif name not in self.bad:
                self.bad.add(name)
                self.log(f"{name} has a mistake in it; keeping the previous version")

    def stop_now(self):
        """True when whatever is going on should give way: pause, new plan, one-off commands or an update."""
        before = self.plan.get("plan_id")
        self.reload()
        return bool(self.plan.get("paused") or self.plan.get("plan_id") != before or self.updated()
                    or self.pending_commands())

    def nap(self, s):
        """Sleep in short steps. Returns True if something needs attention."""
        while s > 0:
            self._sleep(min(3, s))
            s -= 3
            if self.stop_now():
                return True
        return False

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
                if re.search(NEVER, allt):
                    break                # never tap around on these
                if n < 4:
                    self.tap(BACK, 3)    # back arrow is top left on every full screen
                else:
                    self.wait(5)
        self.stuck += 1
        cv2.imwrite(P("stuck.jpg"), self.last_im)
        self.log("Unknown screen, saved as stuck.jpg. Waiting before trying again.")
        self.report("stuck: unknown screen, see stuck.jpg")
        self.wait(min(120, 20 * self.stuck))
        return None

    # -- one-off commands
    def pending_commands(self):
        data, ok = read_json("commands.json")
        return data if ok and data and data.get("id") != self.st["last_command"] else None

    def run_commands(self, data):
        """{"id": "a1", "stay": true, "actions": [{"tap": [x, y]}, {"swipe": [x1, y1, x2, y2]},
        {"wait": 2}, {"shot": "name"}, {"read": true}]} with positions on a 1280x720 picture.
        With "stay", sweeping waits up to 5 minutes for the next commands."""
        stay = True
        while stay:
            out = {"id": data.get("id"), "shots": [], "text": [], "error": None}
            self.st["last_command"] = data.get("id")
            self.save_state()
            try:
                for a in data.get("actions", [])[:60]:
                    f = lambda x, y: (min(max(float(x), 0), FRAME[0] - 1) / FRAME[0], min(max(float(y), 0), FRAME[1] - 1) / FRAME[1])
                    if "tap" in a:
                        self.tap(f(*a["tap"]), 0.8)
                    elif "swipe" in a:
                        x1, y1, x2, y2 = a["swipe"]
                        self.d.swipe(f(x1, y1), f(x2, y2), int(a.get("ms", 450)))
                        self.wait(0.8)
                    elif "wait" in a:
                        self._sleep(min(30, float(a["wait"])))
                    elif "shot" in a:
                        name = "shot_" + re.sub(r"\W", "", str(a["shot"]))[:30] + ".jpg"
                        cv2.imwrite(P(name), cv2.resize(self.shot(), FRAME, interpolation=cv2.INTER_AREA),
                                    [cv2.IMWRITE_JPEG_QUALITY, 75])
                        out["shots"].append(name)
                    elif "read" in a:
                        out["text"].append([[t, round(fx(x) * FRAME[0]), round(fy(y) * FRAME[1])]
                                            for t, x, y in self.r.read(self.shot())])
            except Exception as e:
                out["error"] = repr(e)
            write_json("results.json", out)
            self.log(f"Commands {out['id']} done" + (f" with an error: {out['error']}" if out["error"] else ""))
            stay, end = bool(data.get("stay")), self.now() + 300
            while stay and self.now() < end:
                self._sleep(1)
                nxt = self.pending_commands()
                if nxt:
                    data = nxt
                    break
            else:
                stay = False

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
            if lv is None or lv < self.low:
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
        top, tried, skipped = allowed_max, set(), {}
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

    # -- sending
    def rules(self):
        return [{**RULE, **r} for r in self.plan.get("sweep", []) if r.get("commander")]

    def check_row(self, row, mob=None):
        """(rule, '') if the plan lets this army sweep this mob now, otherwise (rule or None, why not)."""
        rule = next((r for r in self.rules() if plain(r["commander"]) == plain(row["name"])), None)
        if rule is None:
            return None, "not in the plan"
        c = self.cmd.setdefault(rule["commander"], {"sweeps": 0, "power_at_start": row["power"]})
        c.update({k: row[k] for k in ("level", "stamina", "power") if row[k] is not None}, seen=time.strftime("%H:%M:%S"))
        why = ""
        if row["stamina"] is None or row["power"] is None:
            why = "could not read stamina or power"
        elif row["stamina"] < rule["min_stamina"]:
            why = "low stamina"
        elif row["power"] < rule["min_power"]:
            why = "army below the plan's minimum power"
        c["waiting_for"] = why
        if not why and mob:
            if not rule["min_level"] <= mob[0] <= rule["max_level"]:
                why = "mob level"
            elif any(plain(a) in plain(mob[2]) for a in rule["avoid"]):
                why = "mob type"
        return rule, why

    def try_send(self, mob):
        """Mob card is open. Returns sent, range (out of reach), busy (nobody free), skip (not for
        whoever is free), far or error."""
        level, where = mob[:2]
        self.tap(SWEEP, 3)
        im = self.shot()
        if self.r.screen(im) != "armies":
            self.to_map()
            return "error"
        best, blocked, unsuited, far = None, 0, 0, 0
        for page in range(4):
            rows = [r for r in self.r.armies(im) if r["y"] < 640]
            for row in rows:
                rule, why = self.check_row(row, mob)
                if rule is None:
                    continue
                if why:
                    unsuited += why in ("mob level", "mob type")
                    continue
                self.tap(pt(243, row["y"] + 75), 1.5)
                ok, secs, cost = self.r.order(self.shot())
                if not ok:
                    blocked += 1
                elif cost and row["stamina"] < cost:
                    self.cmd[rule["commander"]]["waiting_for"] = "low stamina"
                elif secs > rule["max_march_minutes"] * 60:
                    far += 1
                elif best is None or secs < best[1]:
                    best = (row["name"], secs, rule["commander"])
            if best or len(rows) < 3:
                break
            names = {r["name"] for r in rows}
            self.d.swipe(pt(243, 640), pt(243, 200))
            self.wait(1.5)
            im = self.shot()
            if {r["name"] for r in self.r.armies(im) if r["y"] < 640} <= names:
                break
        if best is None:
            self.tap(BACK, 2)
            return "range" if blocked else "far" if far else "skip" if unsuited else "busy"
        name, secs, who = best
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
        self.sent.append((self.now(), who, level, where))
        self.cmd[who]["sweeps"] += 1
        self.log(f"{who} -> level {level} {mob[2] or 'mob'} at {where}, march {secs // 60}:{secs % 60:02d}, "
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
        if self.r.screen(im) == "reports":
            rows = self.r.read(im, 80, 150, 442, 640)
            for t, x, y in rows:
                word = t.strip().lower()
                if word not in ("defeat", "draw"):
                    continue
                age = " ".join(u for u, ux, uy in rows if abs(uy - y) < 14 and ux > 300).lower()
                m = re.search(r"(\d+)\s*m", age)
                if not ("now" in age or (m and int(m.group(1)) <= every)):
                    continue
                self.tap(pt(260, y + 20), 2)
                txt = self.r.read(self.shot(), 480, 330, 1400, 385)
                name = " ".join(u for u, ux, _ in txt if ux < 850 and not re.fullmatch(r"\d+", u))
                name = re.sub(r"^\s*\d+\s*", "", name).strip()
                lvs = [int(u) for u, ux, _ in txt if ux > 1050 and re.fullmatch(r"\d+", u)]
                self.results.append({"time": time.strftime("%H:%M"), "result": word, "commander": name or None,
                                     "mob_level": lvs[0] if lvs else None})
                self.log(f"{word.capitalize()}: {name or 'unknown'} against level {lvs[0] if lvs else '?'}")
        self.to_map()

    # -- looking at and outfitting armies
    def open_city_card(self):
        if not self.go_anchor("home"):
            return False
        for _ in range(3):
            im = self.shot()
            if self.r.find_text(im, r"^Enter$", (850, 340, 1300, 420)):
                return True
            if self.r.screen(im) != "map":
                self.tap(BACK, 2)
            else:
                self.tap(pt(728, 470), 3)        # the city fills the middle of the screen
        return False

    def open_army_screen(self):
        if not self.open_city_card():
            return False
        x, y = self.r.find_text(self.last_im, r"^Enter$", (850, 340, 1300, 420))
        self.tap(pt(x, y), 7)
        at = self.r.find_text(self.shot(), r"^Army$", (150, 200, 900, 420))
        if not at:
            return False
        self.tap(pt(at[0], at[1] - 70), 4)
        return bool(self.r.find_text(self.shot(), r"Outfit", (1240, 760, 1438, 815)))

    def each_army(self):
        """Yield every army row on an army list, scrolling down. The row is on screen when yielded."""
        seen = set()
        for _ in range(12):
            new = [r for r in self.r.armies(self.shot()) if r["y"] < 650 and plain(r["name"]) not in seen]
            if not new:
                return
            for r in new:
                seen.add(plain(r["name"]))
                yield r
            self.d.swipe(pt(243, 640), pt(243, 250), 700)
            self.wait(1.5)

    def scan(self):
        """Record every army (level, stamina, power, troops) and the reserves. Changes nothing."""
        self.log("Looking over the armies")
        armies = {}
        if self.open_city_card():
            at = self.r.find_text(self.last_im, r"^Summon$", (850, 420, 1300, 510))
            if at:                               # this list shows stamina for every army; only read it
                self.tap(pt(*at), 3)
                if self.r.screen(self.shot()) == "armies":
                    for r in self.each_army():
                        armies[r["name"]] = {k: r[k] for k in ("level", "stamina", "power")}
        self.to_map()
        reserves = {}
        if self.open_army_screen():
            for r in self.each_army():
                self.tap(pt(243, r["y"] + 75), 2)
                im = self.shot()
                a = armies.setdefault(r["name"], {"level": r["level"], "stamina": None, "power": r["power"]})
                a["in_city"] = True
                a["troops"] = [self.r.num(t) for t, x, y in self.r.read(im, 640, 200, 1400, 460) if self.r.num(t)]
                m = re.search(r"(\d+)\s*/\s*(\d+)", " ".join(t for t, _, _ in self.r.read(im, 1000, 130, 1160, 165)))
                if m:
                    a["command"] = f"{m.group(1)}/{m.group(2)}"
            self.tap(OUTFIT, 4)
            for _ in range(6):
                got = self.r.reserves(self.shot())
                if set(got) <= set(reserves):
                    break
                reserves.update(got)
                self.d.swipe(pt(1050, 690), pt(300, 690), 700)
                self.wait(1.5)
        self.to_map()
        self.st.update(armies=armies, reserves=reserves, scanned=time.strftime("%Y-%m-%d %H:%M:%S"))
        self.save_state()
        self.log(f"Found {len(armies)} armies and {len(reserves)} kinds of reserve troops")

    def outfit(self, job):
        """Set the unit counts of one army as the plan says. Confirms only if every count is right."""
        want, who = {plain(k): int(v) for k, v in job["units"].items()}, job["commander"]
        if not self.open_army_screen():
            return "could not open the army screen"
        row = next((r for r in self.each_army() if plain(r["name"]) == plain(who)), None)
        if row is None:
            return "not in the city"
        self.tap(pt(243, row["y"] + 75), 2)
        self.tap(OUTFIT, 4)
        im = self.shot()
        slots, _, cap = self.r.outfit(im)
        head = " ".join(t for t, _, _ in self.r.read(im, 1000, 35, 1300, 75))
        if plain(who) not in plain(head):
            return "the wrong army opened; nothing changed"
        units = {}
        for i, count, most in slots:             # tapping a count opens a card with the unit's name
            self.tap(pt((453, 595, 846)[i], (114, 214, 315)[i]), 2)
            title = self.r.read(self.shot(), 850, 190, 1290, 242)
            self.tap(CARD_CLOSE, 2)
            name = " ".join(t for t, _, _ in title)
            units[plain(re.sub(r"^[IlVⅠ-Ⅴ1|]+\s+", "", name))] = (i, count, most)
        missing = [k for k in want if k not in units]
        if missing:
            return f"not in this army yet, so nothing changed: {', '.join(missing)}. It has {', '.join(units)}"
        for k in sorted(want, key=lambda k: want[k] - units[k][1]):      # reductions first, to free command
            i, _, most = units[k]
            y, a, b = SLOTS[i]
            for _ in range(5):
                now = {s[0]: s[1] for s in self.r.outfit(self.shot())[0]}.get(i)
                if now is None or abs(now - want[k]) <= self.near(want[k]):
                    break
                pos = lambda n: pt(a + (b - a) * min(1, n / most), y)
                self.d.swipe(pos(now), pos(want[k]), 900)
                self.wait(1)
        got, used, cap = self.r.outfit(self.shot())
        got = {s[0]: s[1] for s in got}
        final = {k: got.get(units[k][0]) for k in want}
        if any(v is None or abs(v - want[k]) > self.near(want[k]) for k, v in final.items()):
            self.to_map()
            return f"could not reach those counts, so nothing was saved. Got {final}, command {used}/{cap}"
        self.tap(CONFIRM, 4)
        self.to_map()
        return f"done: {final}, command {used}/{cap}"

    @staticmethod
    def near(n):
        return max(50, n * 0.03)

    def do_outfits(self):
        pid = str(self.plan.get("plan_id"))
        done = self.st["outfit"].setdefault(pid, {})
        for job in self.plan.get("outfit", []):
            if job["commander"] in done:
                continue
            self.report(f"outfitting {job['commander']}")
            done[job["commander"]] = res = self.outfit(job)
            self.log(f"Outfit {job['commander']}: {res}")
            self.save_state()
            if self.stop_now():
                return
        self.st["outfit"] = {k: v for k, v in list(self.st["outfit"].items())[-5:]}

    # -- main loop
    def cycle(self):
        self.reload()
        todo = self.pending_commands()
        if todo:
            self.run_commands(todo)
            return
        if self.plan.get("scan") and self.st.get("scan_done") != self.plan.get("plan_id"):
            self.scan()
            self.st["scan_done"] = self.plan.get("plan_id")
            self.save_state()
        if self.plan.get("paused"):
            self.report("paused")
            self.nap(15)
            return
        self.do_outfits()
        rules = self.rules()
        if not rules:
            self.report("waiting for a plan")
            self.nap(15)
            return
        if self.now() - self.last_report > self.cfg["report_check_minutes"] * 60:
            self.check_reports()
        self.report("looking for a mob")
        self.low = min(r["min_level"] for r in rules)
        outcomes = set()
        for mob in self.find(max(r["max_level"] for r in rules)):
            outcome = self.try_send(mob)
            outcomes.add(outcome)
            if outcome == "sent":
                self.used[mob[1]] = self.now() + 1800
                self.mark_idle(False)
                self.report("sent")
                return
            if self.stop_now():
                return
            if outcome == "busy":
                self.hold(mob)               # the target is ready; wait for an army
                return
            self.used[mob[1]] = self.now() + {"range": 7200, "far": 3600, "skip": 120}.get(outcome, 60)
            self.mark_idle(True)
            self.report()
        self.log("Nothing the plan allows is in reach right now. Trying again in a minute.")
        self.report("no mobs in reach for this plan")
        self.nap(60)

    def mark_idle(self, idle):
        if idle and self.idle_since is None:
            self.idle_since = self.now()
        elif not idle and self.idle_since is not None:
            self.idle_total += self.now() - self.idle_since
            self.idle_since = None

    def hold(self, mob):
        self.mark_idle(False)
        waiting = {n: c["waiting_for"] for n, c in self.cmd.items() if c.get("waiting_for")}
        self.log(f"Level {mob[0]} target ready at {mob[1]}; waiting for an army." +
                 (f" Not available: {waiting}" if waiting else ""))
        end = self.now() + 900
        while self.now() < end:
            im = self.to_map()
            if im is None:
                return
            t = self.r.timers(im)
            self.report("target ready, waiting for an army")
            nobody = not t and self.cmd and all(c.get("waiting_for") for c in self.cmd.values())
            if self.nap(120 if nobody else max(2, min(45, min(t, default=10)))):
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
                self.report("sent")
            if out != "busy":
                return

    def run(self):
        self.log("Started. Press Ctrl+C here to stop, or set paused to true in plan.json.")
        fails = 0
        while True:
            try:
                if self.updated():
                    self._sleep(3)
                    self.log("The script was updated; restarting")
                    sys.exit(3)              # start.bat starts it again
                self.cycle()
                fails = 0
            except KeyboardInterrupt:
                self.log("Stopped.")
                self.report("stopped")
                return
            except Exception as e:
                fails += 1
                self.log(f"Problem: {e!r}")
                with open(P("errors.log"), "a", encoding="utf-8") as f:
                    f.write(traceback.format_exc() + "\n")
                self.report("error, retrying")
                self._sleep(min(120, 5 * fails))


MOB_CENTRED = pt(945, 425)      # backing out of Choose Army leaves the mob here


def check(dev, r):
    im = dev.shot()
    cv2.imwrite(P("check.jpg"), im)
    info = {"adb": dev.adb, "emulator": dev.serial, "game": dev.package, "display": dev.display,
            "picture": [dev.w, dev.h], "screen": r.screen(im), "text": [t for t, _, _ in r.read(im)]}
    write_json("check.json", info)
    print(json.dumps({k: v for k, v in info.items() if k != "text"}, indent=1))
    print("OK: the game map was recognised." if info["screen"] == "map" else
          "Connected, but the game map was not recognised. Open the game on the world map and run this again.")


if __name__ == "__main__":
    cfg = load_config()
    if cfg is None:
        raise SystemExit("config.json has a mistake in it (often a missing comma or quote).")
    print("Connecting to the emulator and loading text recognition...", flush=True)
    dev, reader = Device(cfg), Reader()
    check(dev, reader) if "--check" in sys.argv else Sweeper(dev, reader, cfg).run()
