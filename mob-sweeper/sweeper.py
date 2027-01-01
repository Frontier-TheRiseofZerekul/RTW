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
import argparse
from collections import OrderedDict, deque
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json, logging, os, re, sys, time, traceback
from control import ControlChanged, atomic_json, read_object, runner_lock, validate_config, validate_plan
import cv2, numpy as np
from emulator import Device
from maintenance_flow import KINDS, MaintenanceFlow
from policy import (OBSERVATION_VERSION, VERIFIED_DIFFICULTIES, available_commands, comparable_reports, exclusions, historical_gate,
                    metrics, normalized, occupied, profitable_targets, record_metrics, reward_rates, reward_totals,
                    roster_status, selection_lists, target_score)

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)
CONFIG = {
    "search_from_stationed_armies": True,
    "search_rings": 2,           # how far to look around the city: 0 to 3
    "spots_to_compare": 3,       # spots to check for a better level before settling
    "empty_spot_retry_minutes": 8,
    "report_check_minutes": 10,
    "lag_seconds": 0,            # raise if taps land before the game has loaded
    "adb_path": "", "adb_serial": "", "adb_server_port": None, "display_id": None, "package": "",
}
# One entry of plan["sweep"]
RULE = {"min_level": 1, "max_level": 99, "min_stamina": 10, "min_power": 0, "max_march_minutes": 60, "avoid": []}


def write_json(name, data):
    atomic_json(P(name), data)


def load_config():
    return {**CONFIG, **validate_config(read_object(P("config.json"), {}))}


def load_plan():
    return validate_plan(read_object(P("plan.json"), {}))


def plan_revision(plan):
    content = json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


plain = normalized


# ---------------------------------------------------------------- screen reading
# Positions were measured on a 1456x819 picture whose game area was x 18-1438, y 23-819.
fx = lambda x: (x - 18) / 1420
fy = lambda y: (y - 23) / 796
pt = lambda x, y: (fx(x), fy(y))
BACK, CASTLE, SEARCH, MOBS, REPORTS = pt(80, 55), pt(62, 165), pt(147, 153), pt(214, 80), pt(1396, 525)
BATTLE_CHART, BATTLE_CHART_CLOSE = pt(1228, 692), pt(1368, 120)
MOB_TAB = pt(67, 181)
SL_LEFT, SL_RIGHT, MINUS, GO = pt(370, 437), pt(575, 437), pt(342, 437), pt(469, 535)
MOB, SWEEP, SEND, GROUND = pt(1022, 425), pt(1190, 424), pt(1358, 743), pt(760, 640)
ICONS = [pt(60, 366), pt(60, 445), pt(60, 525)]


class Reader:
    def __init__(self, inference_threads=None, fast_scene=True):
        logging.disable(logging.WARNING)
        from rapidocr import RapidOCR
        self.inference_threads = inference_threads
        params = {"EngineConfig.onnxruntime.intra_op_num_threads": inference_threads,
                  "EngineConfig.onnxruntime.inter_op_num_threads": 1} if inference_threads is not None else {}
        self.ocr = RapidOCR(params=params)
        self.scene_ocr = RapidOCR(params={**params, "Det.limit_side_len": 512}) if fast_scene else None
        self.frame = None
        self.crops = {}
        self.previous_crops = OrderedDict()
        self.ocr_cache_hits = 0
        self.ocr_calls = 0
        self.ocr_seconds = 0.0

    def invalidate(self):
        self.frame = None
        self.crops.clear()
        self.previous_crops.clear()

    def read(self, im, x0=18, y0=23, x1=1438, y1=819, *, scene=False):
        """Text in a region as (text, x, y), in the 1456x819 measuring frame."""
        box = (x0, y0, x1, y1)
        # text in very thin strips can be missed, so read a larger area and keep what is inside the box
        px, py = max(0, 320 - (x1 - x0)) / 2, max(0, 170 - (y1 - y0)) / 2
        if px or py:
            wide = self._read(im, max(18, x0 - px), max(23, y0 - py), min(1438, x1 + px), min(819, y1 + py), scene=scene)
            wide = [o for o in wide if box[0] <= o[1] <= box[2] and box[1] <= o[2] <= box[3]]
            if wide:
                return wide
        return self._read(im, *box, scene=scene)

    def _read(self, im, x0, y0, x1, y1, *, scene=False):
        if im is not self.frame:
            self.frame = im
            self.crops.clear()
        area = x0, y0, x1, y1
        key = area, scene
        if key not in self.crops:
            self.crops[key] = self._recognize(im, *area, scene=scene)
        return self.crops[key]

    def _recognize(self, im, x0, y0, x1, y1, *, scene=False):
        h, w = im.shape[:2]
        a, b = max(0, int(fx(x0) * w)), max(0, int(fy(y0) * h))
        c = im[b:int(fy(y1) * h), a:int(fx(x1) * w)]
        key = (h, w, x0, y0, x1, y1, scene)
        previous = self.previous_crops.get(key)
        if previous is not None and np.array_equal(c, previous[0]):
            self.previous_crops.move_to_end(key)
            self.ocr_cache_hits += 1
            return previous[1]
        if c.nbytes <= 512 * 1024:
            pixels = c.copy()
        else:
            pixels = None
        s = max(1.0, 1456 / w)
        if s > 1.05:
            c = cv2.resize(c, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
        else:
            s = 1.0
        start = time.perf_counter()
        engine = self.scene_ocr if scene else self.ocr
        r = engine(c, use_det=True, use_cls=False, use_rec=True)
        self.ocr_seconds += time.perf_counter() - start
        self.ocr_calls += 1
        result = [(t, (float(q[:, 0].mean()) / s + a) / w * 1420 + 18, (float(q[:, 1].mean()) / s + b) / h * 796 + 23)
                  for q, t in zip(r.boxes, r.txts)] if r.txts else []
        if pixels is not None:
            self.previous_crops[key] = pixels, result
            self.previous_crops.move_to_end(key)
            if len(self.previous_crops) > 24:
                self.previous_crops.popitem(last=False)
        return result

    @staticmethod
    def num(t):
        d = re.sub(r"\D", "", t)
        return int(d) if d else None

    def screen(self, im, *, fast=True):
        """Which screen is this?"""
        top_box, menu_box = (100, 25, 1100, 95), (850, 790, 1300, 819)
        if fast and self.scene_ocr is not None:
            title = " ".join(t for t, _, _ in self.read(im, *top_box, scene=True))
            if re.search(r"\bNotification\b", title):
                return "reports"
            if "Choose Army" not in title:
                menu = " ".join(t for t, _, _ in self.read(im, *menu_box, scene=True))
                if len(set(re.findall(r"\b(?:Items|Commander|Mathom|Warband)\b", menu))) >= 2:
                    return self.map_screen(im)
        top = " ".join(t for t, _, _ in self.read(im, *top_box))
        if "Choose Army" in top:
            return "armies"
        if "Notification" in top:
            return "reports"
        low = " ".join(t for t, _, _ in self.read(im, *menu_box))
        if re.search(r"ommander|arband|athom|tems", low):
            return self.map_screen(im)
        return "other"

    def map_screen(self, im):
        panel = " ".join(t for t, _, _ in self.read(im, 310, 210, 625, 345))
        if "wandering" in panel:
            return "search"
        return "other search" if re.search(r"Starting point|resource|Search for", panel) else "map"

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

    def sweep_target(self, im):
        """The army screen labels the map unit and combat level in separate regions."""
        if self.screen(im) != "armies" or not self.find_text(im, r"^Sweep$", (600, 23, 1250, 95)):
            return None
        location = " ".join(t for t, _, _ in self.read(im, 760, 250, 1200, 392))
        order = " ".join(t for t, _, _ in self.read(im, 560, 665, 930, 752))
        coords = re.search(r"\((\d{1,4})\s*[,.:]\s*(\d{1,4})\)", location)
        level = re.search(r"\bLv\.?\s*(\d{1,2})\b", order)
        if coords and level:
            return int(level[1]), [int(coords[1]), int(coords[2])]
        return None

    def encounter_difficulty(self, im):
        words = sorted(self.read(im, 690, 473, 1185, 542), key=lambda token: token[1])
        if len(words) == 1:
            label = normalized(words[0][0])
        elif len(words) == 2:
            (left, x1, y1), (right, x2, y2) = words
            if not (110 <= x2 - x1 <= 185 and abs(y2 - y1) <= 8):
                return None
            label = normalized(f"{left} {right}")
        else:
            return None
        return label if label in VERIFIED_DIFFICULTIES else None

    @staticmethod
    def panel_capacity(tokens, decimal=False, limit=None):
        pattern = r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*/\s*(\d+(?:,\d{3})*)" if decimal else r"(\d+)\s*/\s*(\d+)"
        candidates = []
        for token, _, _ in tokens:
            match = re.fullmatch(pattern, token.strip())
            if not match:
                continue
            used = float(match[1].replace(",", "")) if decimal else int(match[1])
            capacity = int(match[2].replace(",", ""))
            if 0 <= used <= capacity and capacity and (limit is None or capacity <= limit):
                candidates.append({"used": used, "capacity": capacity})
        return candidates[0] if len(candidates) == 1 else None

    def read_queue_counter(self, im, box):
        # Direct recognition excludes the adjacent hourglass, which full-line OCR can read as an 8.
        h, w = im.shape[:2]
        x0, y0, x1, y1 = box
        crop = im[int(fy(y0) * h):int(fy(y1) * h), int(fx(x0) * w):int(fx(x1) * w)]
        if crop.size == 0:
            return None
        enlarged = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        padded = cv2.copyMakeBorder(enlarged, 6, 6, 6, 6, cv2.BORDER_REPLICATE)
        start = time.perf_counter()
        recognized = self.ocr(padded, use_det=False, use_cls=False, use_rec=True)
        self.ocr_seconds += time.perf_counter() - start
        self.ocr_calls += 1
        return self.panel_capacity([(token, 0, 0) for token in recognized.txts or ()], limit=20)

    def maintenance_status(self, im):
        """Read display-level gauges. Aggregate queue counts do not qualify an enqueue."""
        title = self.find_text(im, r"^Apothecary$", (115, 23, 550, 102))
        if title:
            occupancy = self.panel_capacity(self.read(im, 156, 137, 382, 201), decimal=True)
            draft = self.treatment_draft(im)
            if draft is not None:
                draft["visible_rows"] = self.treatment_rows(im)
                draft["complete_selection"] = False
            return {"panel": "apothecary", "occupancy": occupancy,
                    "percent": round(occupancy["used"] * 100 / occupancy["capacity"], 2) if occupancy else None,
                    "draft": draft}
        title = self.find_text(im, r"^Barracks$", (115, 23, 550, 102))
        if title:
            space = self.panel_capacity(self.read(im, 777, 23, 1040, 82), decimal=True)
            conscript = self.read_queue_counter(im, (1310, 749, 1352, 775)) if self.find_text(
                im, r"^Conscript$", (1250, 767, 1425, 814)) else None
            hire = self.read_queue_counter(im, (1143, 750, 1174, 776)) if self.find_text(
                im, r"^Hire$", (1100, 767, 1210, 814)) else None
            return {"panel": "barracks", "space": space, "aggregate_queues": {"conscript": conscript, "hire": hire},
                    "individual_queue_state": None}
        if self.find_text(im, r"^Conscript$", (115, 23, 550, 102)):
            return self.conscript_status(im)
        return self.outfit_reserve_status(im)

    def conscript_status(self, im):
        """Read an idle-slot grid as screen positions. Active jobs and draft rows need separate proof."""
        tokens = self.read(im, 43, 625, 495, 774)
        if not any(t.strip() == "Queue" and 635 <= y <= 655 for t, _, y in tokens):
            return None
        positions = {"upper_left": (174, 691), "upper_right": (393, 691),
                     "lower_left": (174, 748), "lower_right": (393, 748)}
        idle = {}
        for position, (center_x, center_y) in positions.items():
            labels = [text.strip() for text, x, y in tokens if abs(x - center_x) <= 28 and abs(y - center_y) <= 16]
            idle[position] = "idle" if labels == ["Idle"] else None
        empty = self.find_text(im, r"^Drag any unit to conscript it$", (515, 678, 940, 754))
        draft = self.conscript_draft(im, tokens, positions) if empty is None else None
        return {"panel": "conscript", "visible_slots": idle, "empty_draft": True if empty else None, "draft": draft}

    def conscript_draft(self, im, queue, positions):
        """Pair an unsubmitted quantity and duration with the same values above a troop slider."""
        def batch(tokens):
            counts = [int(t[1:].replace(",", "")) for t in tokens if re.fullmatch(r"\+[1-9]\d*(?:,\d{3})*", t)]
            times = [match.groups() for t in tokens if (match := re.fullmatch(r"(\d{2}):([0-5]\d):([0-5]\d)", t))]
            if len(counts) == len(times) == 1:
                hours, minutes, seconds = map(int, times[0])
                return counts[0], hours * 3600 + minutes * 60 + seconds
            return None

        drafts = []
        for position, (center_x, center_y) in positions.items():
            row = [text.strip() for text, x, y in queue if center_x - 62 <= x <= center_x + 55
                   and abs(y - center_y) <= 18]
            if "Idle" not in row and (details := batch(row)):
                drafts.append((position, details))
        if len(drafts) != 1:
            return None
        position, (quantity, seconds) = drafts[0]
        if not seconds:
            return None
        slider_tokens = self.read(im, 85, 110, 1395, 493)
        matching_sliders = 0
        for token, x, y in slider_tokens:
            if token.strip() not in (f"+{quantity}", f"+{quantity:,}"):
                continue
            labels = [text.strip() for text, tx, ty in slider_tokens if x <= tx <= x + 140 and abs(y - ty) <= 8]
            if batch(labels) == (quantity, seconds):
                matching_sliders += 1
        return {"position": position, "quantity": quantity, "duration_seconds": seconds} if matching_sliders == 1 else None

    def outfit_reserve_status(self, im):
        """Read the visible reserve strip without treating it as a complete inventory."""
        header = [match[1] for token, _, _ in self.read(im, 1000, 23, 1270, 70)
                  if (match := re.fullmatch(r"[1-9]\d?\s+([^\W\d_][^\d]+)", token.strip()))]
        if len(header) != 1:
            return None
        command = self.panel_capacity(self.read(im, 1000, 120, 1150, 173))
        if command is None:
            return None
        strip = self.read(im, 100, 723, 1240, 802)
        labels = [(token.strip(), x) for token, x, y in strip if 738 <= y <= 764
                  and re.fullmatch(r"[^\W\d_][^\W\d_ '\u2019-]+", token.strip())]
        values = [(int(token.strip().replace(",", "")), x) for token, x, y in strip if 774 <= y <= 797
                  and re.fullmatch(r"\d+(?:,\d{3})*", token.strip())]
        if len(labels) < 2 or len({normalized(label) for label, _ in labels}) != len(labels):
            return None
        reserves = {}
        for label, x in labels:
            nearby = [value for value, vx in values if abs(vx - x) <= 22]
            reserves[label] = nearby[0] if len(nearby) == 1 else None
        if not any(value is not None for value in reserves.values()):
            return None
        return {"panel": "outfit_reserves", "commander": header[0], "command": command,
                "visible_reserves": reserves, "complete_roster": False}

    def treatment_draft(self, im):
        """Read the unsubmitted total, separately from rounded inventory and queue state."""
        actions = {t.strip() for t, _, _ in self.read(im, 570, 709, 1350, 779)}
        if not {"Select all", "Treat"} <= actions:
            return None
        cost, durations = [], []
        for token, x, y in self.read(im, 650, 605, 1370, 692):
            if not 627 <= y <= 656:
                continue
            if 980 <= x <= 1150:
                match = re.fullmatch(r"(\d+(?:,\d{3})*)\s*/\s*\d+(?:,\d{3})*(?:\.\d+)?[kKmMbB]?",
                                     token.strip())
                if match:
                    cost.append(int(match[1].replace(",", "")))
            if 1210 <= x <= 1340:
                match = re.fullmatch(r"(\d{2,}):([0-5]\d):([0-5]\d)", token.strip())
                if match:
                    hours, minutes, seconds = map(int, match.groups())
                    durations.append(3600 * hours + 60 * minutes + seconds)
        if len(cost) != 1 or len(durations) != 1 or bool(cost[0]) != bool(durations[0]):
            return None
        return {"grain_cost": cost[0], "duration_seconds": durations[0]}

    def treatment_rows(self, im):
        """Pair complete, visible troop labels with their own draft quantity row."""
        tokens = self.read(im, 520, 95, 1210, 598)
        labels, amounts = [], []
        names = r"(?:IV|III|II|I|[\u2160-\u2163])\s*([^\W\d_]+(?:[ '\u2019-][^\W\d_]+)*)"
        number = r"\d+(?:,\d{3})*"
        for token, x, y in tokens:
            raw = token.strip()
            if 555 <= x <= 760 and (label := re.fullmatch(names, raw)) and raw not in ("I", "II", "III", "IV"):
                labels.append((label[1], y))
            if 785 <= x <= 1160 and (match := re.fullmatch(rf"Treat wounded soldiers ({number})/({number})", token.strip())):
                selected, wounded = (int(value.replace(",", "")) for value in match.groups())
                if 0 <= selected <= wounded:
                    amounts.append((selected, wounded, y))
        result = {}
        for label, y in labels:
            nearby = [(selected, wounded) for selected, wounded, row_y in amounts if 32 <= y - row_y <= 60]
            if len(nearby) == 1 and sum(normalized(other) == normalized(label) for other, _ in labels) == 1:
                result[label] = {"selected": nearby[0][0], "wounded": nearby[0][1]}
        return result

    def observed_sweeping_marches(self, im):
        # The live minimap timers do not identify an exact target and commander.
        # Supply only independently verified march observations here.
        return ()

    def target_power(self, im):
        tokens = self.read(im, 504, 690, 743, 738)
        values = []
        for token, _, _ in tokens:
            match = re.fullmatch(r"[Xx×]?\s*(\d+(?:,\d{3})*)", token.strip())
            if match:
                values.append(int(match[1].replace(",", "")))
        return values[0] if len(values) == 1 else None

    def battle_evidence(self, im):
        """Read explicitly labelled amounts and qualified icon amounts."""
        rewards = {}
        observations = self.read(im, 460, 478, 1438, 645)
        text = [t.strip() for t, _, _ in observations]
        labels = {"Commander EXP": "commander_xp", "Fellowship EXP": "fellowship_xp",
                  "Ring EXP": "ring_xp", "Mathom Coins": "mathom_coins",
                  "Gems": "gems", "Wood": "wood", "Stone": "stone", "Ore": "ore", "Grain": "grain", "Gold": "gold"}
        for label, key in labels.items():
            matches = [match[1] for line in text if (match := re.fullmatch(
                re.escape(label) + r"\s*[:+]?\s*([\d,]+)", line, re.IGNORECASE))]
            if len(matches) == 1 and re.fullmatch(r"\d+(?:,\d{3})*", matches[0]):
                rewards[key] = int(matches[0].replace(",", ""))
        if any(label == "Reward" for label in text):
            for kind, amount in self.reward_tiles(im, observations).items():
                rewards.setdefault(kind, amount)
        losses = [match[1] for line in text if (match := re.fullmatch(r"Total troop losses\s*:\s*(\d+(?:,\d{3})*)",
                                                                    line, re.IGNORECASE))]
        return rewards, int(losses[0].replace(",", "")) if len(losses) == 1 else None

    def open_experience_tooltip(self, im):
        """Read a labelled EXP tooltip opened by the player on a confirmed battle report."""
        tokens = self.read(im, 140, 308, 1400, 518)
        amounts = self.read(im, 491, 597, 1380, 628)
        keys = {"Commander EXP": "commander_xp", "Fellowship EXP": "fellowship_xp"}
        matches = []
        for title, x, y in tokens:
            if title not in keys or not 367 <= y <= 394:
                continue
            pattern = rf"(\d+(?:,\d{{3}})*) {title} gained"
            gains = [match[1].replace(",", "") for text, tx, ty in tokens
                     if abs(tx - x) <= 72 and 95 <= ty - y <= 125 and (match := re.fullmatch(pattern, text))]
            if len(gains) != 1:
                continue
            count = int(gains[0])
            tile = [text.strip() for text, tx, _ in amounts if 125 <= tx - x <= 215]
            if len(tile) == 1 and re.fullmatch(r"\d+(?:,\d{3})*", tile[0]) and int(tile[0].replace(",", "")) == count:
                matches.append({"type": keys[title], "amount": count})
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def reward_tiles(im, observations):
        """Require a unique qualified icon signature, color, and amount in the same tile."""
        height, width = im.shape[:2]
        amounts = {}
        for x in (542, 665, 788, 911, 1033, 1156, 1279):
            icon = im[round(fy(544) * height):round(fy(589) * height),
                      round(fx(x - 27) * width):round(fx(x + 27) * width)]
            if icon.size == 0:
                continue
            sampled = cv2.resize(icon, (9, 8), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(sampled, cv2.COLOR_BGR2GRAY)
            differences = np.packbits((gray[:, 1:] > gray[:, :-1]).ravel())
            signature = int.from_bytes(differences.tobytes(), "big")
            blue, green, red = sampled.mean((0, 1))
            kind = Reader.reward_signature(signature, green - blue, green - red)
            if kind is None:
                continue
            if kind in {"commander_xp", "fellowship_xp"} and not any(
                    t.strip().casefold().endswith("xp") and abs(x - tx) <= 42 and 545 <= ty <= 570
                    for t, tx, ty in observations):
                continue
            candidates = [t.strip() for t, tx, ty in observations if abs(x - tx) <= 42 and 599 <= ty <= 624]
            if len(candidates) == 1 and re.fullmatch(r"\d+(?:,\d{3})*", candidates[0]):
                amounts.setdefault(kind, []).append(int(candidates[0].replace(",", "")))
        return {key: values[0] for key, values in amounts.items() if len(values) == 1}

    @staticmethod
    def reward_signature(signature, green_blue, green_red):
        signatures = (
            ("commander_xp", (0x426B67C8C8E8E4AD, 0xE46967C8C8E8E4AD), (27, 35), (-8, 0)),
            ("fellowship_xp", (0xD675F74250D852D1, 0xD435F542D0D850D1), (28, 36), (-12, -4)),
            ("gems", (0xF7FBF9F9F9F3E3E3,), (25, 55), (50, 85)),
            ("stone", (0xF6F7F9F0F0F0E064,), (4, 18), (7, 25)),
            ("grain", (0xF6F6E4A4A5AAAECC,), (16, 32), (1, 16)),
        )
        matched = [key for key, bits, blue_bounds, red_bounds in signatures
                   if blue_bounds[0] <= green_blue <= blue_bounds[1]
                   and red_bounds[0] <= green_red <= red_bounds[1]
                   and any((signature ^ candidate).bit_count() <= 4 for candidate in bits)]
        return matched[0] if len(matched) == 1 else None

    def battle_detail(self, im):
        """Read the timestamp, location, displayed attacker and defender level."""
        header = " ".join(t for t, _, _ in self.read(im, 915, 23, 1438, 97))
        stamp = re.search(r"(\d{4})\s*[/.-]\s*(\d{2})\s*[/.-]\s*(\d{2})\s+(\d{2})\s*:\s*(\d{2})\s*:\s*(\d{2})\s*\(?UTC\)?", header)
        coords = re.search(r"\((\d{1,4})\s*[,.:]\s*(\d{1,4})\)", header)
        names = self.read(im, 532, 341, 853, 388)
        levels = self.read(im, 1070, 341, 1220, 396)
        commanders = [re.sub(r"^\d{1,2}\s*(?=[^\W\d_])", "", t.strip())
                      for t, _, _ in names if re.search(r"[^\W\d_]", t)]
        numeric = [int(match[1]) for t, _, _ in levels if (match := re.match(r"^(\d{1,2})(?:\s|$)", t.strip()))]
        if not (stamp and coords and len(commanders) == 1 and len(numeric) == 1):
            return None
        try:
            when = datetime(*(int(part) for part in stamp.groups()), tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None
        return {"reported_at": when, "coordinates": [int(coords[1]), int(coords[2])],
                "commander": commanders[0], "level": numeric[0]}

    def battle_chart(self, im):
        if not (self.find_text(im, r"^Total$", (620, 76, 830, 140))
                and self.find_text(im, r"^Overview$", (90, 150, 350, 250))):
            return False
        return True

    def battle_chart_losses(self, im, summary=None):
        """Only take the allied values from a positively identified Total overview."""
        if not self.battle_chart(im):
            return None
        if summary is not None:
            ally = self.read(im, 443, 312, 790, 358)
            enemy = self.read(im, 1030, 312, 1250, 363)
            if not any(normalized(re.sub(r"^\d{1,2}\s+", "", t.strip())) == normalized(summary["commander"])
                       for t, _, _ in ally):
                return None
            level = re.compile(rf"^{summary['level']}(?:\s|$)")
            if not any(level.match(t.strip()) for t, _, _ in enemy):
                return None
        rows = self.read(im, 410, 520, 820, 603)
        result = {}
        for label in ("Wounded", "Dead"):
            labels = [y for t, x, y in rows if x < 650 and t.strip() == label]
            if len(labels) != 1:
                return None
            values = [int(t.strip().replace(",", "")) for t, x, y in rows if x >= 685 and abs(y - labels[0]) < 11
                      and re.fullmatch(r"\d+(?:,\d{3})*", t.strip())]
            if len(values) != 1:
                return None
            result[label.lower()] = values[0]
        return {**result, "removed_from_army": result["wounded"] + result["dead"]}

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


class Sweeper:
    def __init__(self, dev, reader, cfg, clock=time.time, sleep=time.sleep, once=False, commands=False,
                 monotonic=time.monotonic, maintenance_driver=None):
        self.d, self.r, self.cfg, self.now, self._sleep = dev, reader, cfg, clock, sleep
        self.monotonic = monotonic
        self.used, self.empty, self.plan, self.low = {}, {}, {}, 1
        self.once, self.commands = once, commands
        self.stop_file = os.environ.get("RTW_SWEEPER_STOP_FILE")
        self.revision = None
        self.plan_error = None
        self.last_snapshot = float("-inf")
        self.capture_count = 0
        self.capture_seconds = 0.0
        self.capture_transport_ms = deque(maxlen=256)
        self.capture_decode_ms = deque(maxlen=256)
        self.ready_ms = deque(maxlen=256)
        self.input_gap_ms = deque(maxlen=256)
        self.readiness_ms = deque(maxlen=256)
        self.previous_input = None
        self.next_report_check = 0
        self.travel_observations = {}
        self.cache_key = None
        self.journal = read_object(P("dispatch.json"), {"pending": None, "receipts": []})
        self.journal.setdefault("sessions", {})
        self.journal.setdefault("marches", [])
        if (set(self.journal) != {"pending", "receipts", "sessions", "marches"}
                or not isinstance(self.journal["sessions"], dict) or not isinstance(self.journal["marches"], list) or not isinstance(self.journal["receipts"], list)
                or any(not isinstance(row, dict) for row in self.journal["receipts"])
                or (self.journal["pending"] is not None and not isinstance(self.journal["pending"], dict))):
            raise ValueError("Invalid dispatch journal; leave it in place and inspect it before restarting")
        self.binding = [getattr(dev, name, None) for name in ("serial", "package", "display")]
        self.maintenance = MaintenanceFlow(P("maintenance_receipts.json"), self.binding, clock)
        self.maintenance_driver = maintenance_driver
        self.next_maintenance_check = None
        self.finished_once = False
        self.exit_code = 0
        for receipt in self.journal["receipts"]:
            if receipt["binding"] == self.binding and receipt["reported_at"] + 1800 > clock():
                self.used[tuple(receipt["coordinates"])] = receipt["reported_at"] + 1800
        self.cmd, self.sent, self.log_lines = {}, [], []
        self.idle_since, self.idle_total, self.started = None, 0.0, clock()
        self.stuck, self.state = 0, "starting"
        self.anchor, self.top_seen, self.last_im = None, 0, None
        self.version = self.file_times()
        st = read_object(P("state.json"), {})
        self.st = {"outfit": {}, "armies": {}, "reserves": {}, "last_command": None, **(st or {})}

    # -- helpers
    def log(self, msg):
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        self.log_lines = (self.log_lines + [line])[-80:]
        try:
            path = P("sweeper.log")
            if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
                os.replace(path, P("sweeper.log.1"))
            with open(path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass

    def wait(self, s):
        self._sleep(s + self.cfg["lag_seconds"])

    def input(self, operation, *args, ready=None):
        if ready is None:
            ready = time.perf_counter_ns()
        self.action_allowed()
        invalidate = getattr(self.r, "invalidate", None)
        if invalidate is not None:
            invalidate()
        invoked = time.perf_counter_ns()
        self.ready_ms.append((invoked - ready) / 1_000_000)
        if self.previous_input is not None:
            self.input_gap_ms.append((invoked - self.previous_input) / 1_000_000)
        self.previous_input = invoked
        operation(*args)

    def tap(self, p, delay=0):
        self.input(self.d.tap, *p)
        if delay:
            self.wait(delay)

    def swipe(self, start, end, ms=450):
        self.input(self.d.swipe, start, end, ms)

    @staticmethod
    def sample_summary(samples):
        ordered = sorted(samples)
        if not ordered:
            return {"samples": 0, "p50_ms": None, "p95_ms": None}
        return {"samples": len(ordered),
                "p50_ms": round(ordered[(len(ordered) - 1) // 2], 3),
                "p95_ms": round(ordered[(len(ordered) * 95 + 99) // 100 - 1], 3),
                "max_ms": round(ordered[-1], 3), "over_50_ms": sum(value > 50 for value in ordered)}

    def shot(self):
        start = self.monotonic()
        self.last_im = recognition_frame(self.d.shot(), self.cfg.get("ocr_width"))
        self.capture_seconds += self.monotonic() - start
        self.capture_count += 1
        if hasattr(self.d, "capture_transport_ms"):
            self.capture_transport_ms.append(self.d.capture_transport_ms)
            self.capture_decode_ms.append(self.d.capture_decode_ms)
        return self.last_im

    def save_state(self):
        write_json("state.json", self.st)

    def report(self, state=None):
        """Facts only: what was done and what the armies look like. Decisions are made elsewhere."""
        self.state = state or self.state
        t = self.now()
        idle = self.idle_total + (t - self.idle_since if self.idle_since else 0)
        lv = {}
        for s in self.sent:
            lv[str(s[2])] = lv.get(str(s[2]), 0) + 1
        session_id = self.plan.get("session_id")
        totals = self.session().get("totals") if session_id else None
        if totals is None:
            totals = metrics()
            for battle in self.journal["receipts"]:
                if battle["binding"] == self.binding and battle["reported_at"] >= self.started:
                    record_metrics(totals, battle)
        rewards = reward_totals(totals)
        totals = {**totals, "rewards": rewards}
        requested_concurrency = self.concurrency()
        active = [march for march in self.journal["marches"] if march["binding"] == self.binding]
        maintenance = self.maintenance.data
        ledger = maintenance["sessions"].get(session_id, {})
        maintenance_totals = ledger.get("totals", {}) if ledger.get("binding") == self.binding else {}
        maintenance_receipts = [row for row in maintenance["receipts"]
                                if row["binding"] == self.binding and row["session_id"] == session_id]
        maintenance_schedule = self.maintenance.schedule(session_id, self.revision)["entries"]
        data = {"session_id": session_id, "verified_session": totals,
                "verified_reward_rates": reward_rates(totals, t), "confirmed_marches": active,
                "premium_from_sweeps": {key: rewards[key] for key in ("mathom_coins", "gems")},
                "maintenance": {"status": "pending verification" if self.maintenance.pending else
                                "adapter available" if self.maintenance_driver else "live adapter unavailable",
                                "pending": self.maintenance.pending, "receipts": maintenance_receipts[-20:],
                                "scheduled_checks": maintenance_schedule,
                                "healed_troops_submitted": maintenance_totals.get("heal_units"),
                                "healing_spend": maintenance_totals.get("heal_spend"),
                                "refilled_troops": maintenance_totals.get("refill_units"),
                                "speedups_used": maintenance_totals.get("speedups"),
                                "training": {"units_submitted": maintenance_totals.get("trained"),
                                             "spend": maintenance_totals.get("training_spend")}},
                "requested_concurrency": requested_concurrency, "confirmed_concurrency": len(active),
                "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "state": self.state,
                "plan_id": self.plan.get("plan_id"), "minutes_running": round((t - self.started) / 60, 1),
                "sweeps_total": len(self.sent), "sweeps_last_hour": len([s for s in self.sent if t - s[0] < 3600]),
                "sweeps_by_mob_level": lv, "minutes_ready_army_had_no_target": round(idle / 60, 1),
                "lost_or_drawn": [entry for entry in self.journal["receipts"] if entry["result"] != "victory"][-20:],
                "battle_receipts": self.journal["receipts"][-20:], "pending_dispatch": self.journal["pending"],
                "plan_error": self.plan_error, "sweeping": self.cmd,
                "outfit_results": self.st["outfit"].get(str(self.plan.get("plan_id")), {}),
                "armies_last_scan": self.st["armies"], "reserves_last_scan": self.st["reserves"],
                "scanned": self.st.get("scanned"), "emulator": getattr(self.d, "serial", None),
                "timings": {"captures": self.capture_count,
                            "capture_seconds": round(self.capture_seconds, 2),
                            "capture_transport": self.sample_summary(self.capture_transport_ms),
                            "capture_decode": self.sample_summary(self.capture_decode_ms),
                            "ocr_calls": getattr(self.r, "ocr_calls", 0),
                            "exact_crop_cache_hits": getattr(self.r, "ocr_cache_hits", 0),
                            "ocr_seconds": round(getattr(self.r, "ocr_seconds", 0.0), 2),
                            "decision_ready_to_input": self.sample_summary(self.ready_ms),
                            "inter_input": self.sample_summary(self.input_gap_ms),
                            "screen_observation": self.sample_summary(self.readiness_ms)},
                "log": self.log_lines[-40:]}
        try:
            write_json("report.json", data)
            if self.last_im is not None and t - self.last_snapshot >= 15:
                cv2.imwrite(P("latest.jpg"), cv2.resize(self.last_im, FRAME, interpolation=cv2.INTER_AREA),
                            [cv2.IMWRITE_JPEG_QUALITY, 70])
                self.last_snapshot = t
        except OSError:
            pass

    @staticmethod
    def file_times():
        here = os.path.dirname(os.path.abspath(__file__))
        return [os.path.getmtime(os.path.join(here, n)) for n in ("sweeper.py", "emulator.py", "control.py", "policy.py",
                                                               "maintenance.py", "maintenance_flow.py")]

    def updated(self):
        return self.file_times() != self.version

    def reload(self):
        try:
            plan = load_plan()
        except (ValueError, OSError) as error:
            self.plan, self.revision, self.plan_error = {}, None, str(error)
        else:
            self.plan, self.revision, self.plan_error = plan, plan_revision(plan), None

    def stop_requested(self):
        return bool(self.stop_file and os.path.isfile(self.stop_file))

    def action_allowed(self):
        """Check the live plan before each tap or swipe, without adopting edits mid-action."""
        if self.stop_requested():
            raise ControlChanged("Stop requested")
        try:
            fresh = load_plan()
        except (ValueError, OSError) as error:
            raise ControlChanged(f"Plan unreadable: {error}") from error
        if fresh.get("paused") or plan_revision(fresh) != self.revision or self.updated():
            raise ControlChanged("Plan paused or changed")

    def stop_now(self):
        try:
            self.action_allowed()
        except ControlChanged:
            return True
        return bool(self.pending_commands())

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
                # Unknown screens never license blind back taps.
                break
        self.stuck += 1
        cv2.imwrite(P("stuck.jpg"), self.last_im)
        self.log("Unknown screen, saved as stuck.jpg. Waiting before trying again.")
        self.report("stuck: unknown screen, see stuck.jpg")
        self.wait(min(120, 20 * self.stuck))
        return None

    # -- one-off commands
    def pending_commands(self):
        if not self.commands:
            return None
        data = read_object(P("commands.json"), {})
        return data if data.get("id") and data["id"] != self.st["last_command"] else None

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
                        self.swipe(f(x1, y1), f(x2, y2), int(a.get("ms", 450)))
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
                self.action_allowed()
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
            self.swipe(pt(700, 500), pt(1000, 350))      # step away so the button becomes the castle
            self.wait(1.5)
            im = self.shot()
        if a != "home":
            x, y = {"east": (-325, -130), "west": (325, 130), "north": (-325, 130), "south": (325, -130)}[a[:-1]]
            for _ in range(2 * int(a[-1])):
                self.swipe(pt(800 - x, 430 - y), pt(800 + x, 430 + y))
                self.wait(1.2)
        return True

    def open_search(self):
        def mob_tab(im):
            return self.r.find_text(im, r"^Mobs$", (70, 23, 315, 200))

        def finder(im):
            return self.r.find_text(im, r"^(?:Mobs|Wood|Stone|Ore|Grain)$", (70, 23, 315, 590))

        self.tap(SEARCH)
        im = self.wait_for(finder, limit=3)
        if im is None:
            return None
        if not mob_tab(im):
            self.tap(MOB_TAB)
            if self.wait_for(mob_tab, limit=3) is None:
                return None
        self.tap(MOBS)
        im = self.wait_for_screen("search")
        if im is None:
            return None
        self.swipe(SL_LEFT, SL_RIGHT)
        adjusted = self.wait_for(lambda frame: self.r.screen(frame) == "search" and self.r.panel(frame)[0] is not None)
        return self.r.panel(adjusted)[0] if adjusted is not None else None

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
            self.tap(GO)
            def search_resolved(frame):
                level, _, _, count = self.r.panel(frame)
                if count:
                    return level == lv
                return self.r.find_text(frame, r"No suitable land tile", (565, 370, 950, 500))

            result = self.wait_for(search_resolved, limit=3)
            if result is not None:
                actual, _, _, count = self.r.panel(result)
                if count and actual == lv:
                    return lv, count
            self.empty[(a, lv)] = self.now()
            lv = self.step_down(lv)
        return None

    def step_down(self, lv):
        """Press minus once. Returns the new level, or None at the bottom."""
        if lv <= 1:
            return None
        self.tap(MINUS)

        def lower_level(frame):
            if self.r.screen(frame) != "search":
                return False
            new = self.r.panel(frame)[0]
            return new is not None and new < lv

        observed = self.wait_for(lower_level, limit=3)
        return self.r.panel(observed)[0] if observed is not None else None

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
    def concurrency(self):
        return 1 if self.once else self.plan.get("selection", {}).get("max_concurrent", 1)

    def rules(self):
        selection = self.plan.get("selection", {})
        includes, excludes = selection_lists(self.plan)
        raw = {normalized(rule["commander"]): rule for rule in self.plan.get("sweep", [])}
        rules = [{**RULE, **raw.get(name, {"commander": name})} for name in sorted(includes - excludes)]
        if selection.get("auto_fill", selection.get("mode") == "auto"):
            rules.append({**RULE, **selection.get("auto", {})})
        return rules

    def session(self):
        session = self.journal["sessions"].get(self.plan.get("session_id"), {})
        if session and session["binding"] != self.binding:
            raise ValueError("This session ID belongs to another emulator")
        return session

    def commander_reservations(self):
        session = self.session()
        return list(dict.fromkeys([*session.get("attempted_commanders", []), *session.get("refill_reservations", [])]))

    def restore_search(self):
        session_id = self.plan.get("session_id")
        key = [session_id, self.binding]
        if key == self.cache_key:
            return
        self.cache_key = key
        self.empty.clear()
        self.travel_observations.clear()
        cache = read_object(P("search_cache.json"), {})
        if session_id and cache.get("key") == key:
            for anchor, level, seen in cache.get("empty", []):
                if self.now() - seen < self.cfg["empty_spot_retry_minutes"] * 60:
                    self.empty[anchor, level] = seen
            for name, x, y, seconds, seen in cache.get("travel", []):
                if self.now() - seen < 300:
                    self.travel_observations[name, x, y] = seconds, seen

    def save_search(self):
        if not self.plan.get("session_id"):
            return
        observed = sorted(self.empty.items(), key=lambda entry: entry[1])[-128:]
        travel = sorted(self.travel_observations.items(), key=lambda entry: entry[1][1])[-128:]
        write_json("search_cache.json", {"key": self.cache_key,
                   "empty": [[anchor, level, seen] for (anchor, level), seen in observed],
                   "travel": [[name, x, y, seconds, seen] for (name, x, y), (seconds, seen) in travel]})

    def start_session(self):
        session_id = self.plan.get("session_id")
        if session_id and not self.session():
            sessions = deepcopy(self.journal["sessions"])
            sessions[session_id] = {"binding": self.binding, "started_at": self.now(),
                                    "attempted_commanders": [], "reserved_stamina": 0, "totals": metrics()}
            self.save_journal(self.journal["pending"], self.journal["receipts"], sessions)

    def cap_reason(self, cost=0):
        caps, session = self.plan.get("caps", {}), self.session()
        if self.now() - session.get("started_at", self.now()) >= caps.get("max_runtime_minutes", float("inf")) * 60:
            return "session runtime cap"
        stamina = session.get("reserved_stamina", 0)
        ceiling = caps.get("max_stamina", float("inf"))
        if stamina >= ceiling or stamina + cost > ceiling:
            return "session stamina cap"
        outcomes = session.get("totals", {}).get("outcomes", {})
        if any(outcomes.get(outcome, 0) for outcome in caps.get("stop_on_outcomes", [])):
            return "session stopped after a configured battle outcome"
        return ""

    def matchup(self, row, mob, defender_power, cost, seconds, difficulty):
        reason = self.cap_reason(cost)
        if reason:
            return reason, None
        safety = self.plan.get("safety", {})
        allowed = {normalized(label) for label in safety.get("allowed_difficulties", VERIFIED_DIFFICULTIES)}
        if allowed and difficulty not in allowed:
            return "encounter difficulty unreadable or disallowed", None
        loss_counts = self.session().get("totals", metrics())["losses"]
        remaining = None
        if "max_session_losses" in safety and not loss_counts["unreadable_receipts"]:
            reserved = sum(march.get("loss_reservation", 0) for march in self.journal["marches"]
                           if march.get("session_id") == self.plan.get("session_id"))
            remaining = safety["max_session_losses"] - loss_counts["known_total"] - reserved
        history = [battle for battle in self.journal["receipts"] if battle["binding"] == self.binding]
        comparable = comparable_reports(history, row, mob, defender_power)
        reason = historical_gate(safety, comparable, mob, defender_power, remaining)
        scoring = self.plan.get("scoring")
        if reason or not scoring:
            return reason, None
        score = target_score(scoring, comparable, cost, seconds)
        if score is None or score <= 0:
            return "insufficient profitable reward evidence", None
        return "", score

    def check_row(self, row, mob=None):
        """(rule, '') if the plan lets this army sweep this mob now, otherwise (rule or None, why not)."""
        status = roster_status(self.plan, self.commander_reservations(), row["name"])
        if status:
            return None, status
        if occupied(self.journal["marches"], row["name"], mob[1] if mob else None):
            return None, "commander or target already marching"
        rules = self.rules()
        rule = next((r for r in rules if "commander" in r and plain(r["commander"]) == plain(row["name"])), None)
        if rule is None:
            rule = {**rules[-1], "commander": row["name"]}
        elif rule["commander"] == normalized(row["name"]):
            rule = {**rule, "commander": row["name"]}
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
        if not available_commands(self.concurrency(), self.journal["marches"], self.journal["pending"]):
            return "pending"
        if occupied(self.journal["marches"], coordinates=mob[1]):
            return "skip"
        if self.r.card(self.shot()) != mob:
            return "error"
        self.tap(SWEEP)
        im = self.wait_for_screen("armies")
        if im is None:
            return "error"
        best, blocked, unsuited, far = None, 0, 0, 0
        x, y = mob[1]
        for page in range(4):
            rows = [r for r in self.r.armies(im) if r["y"] < 640]
            def recent_travel(row):
                seconds, seen = self.travel_observations.get((normalized(row["name"]), x, y), (float("inf"), 0))
                return seconds if self.now() - seen < 300 else float("inf")

            for row in sorted(rows, key=recent_travel):
                rule, why = self.check_row(row, mob)
                if rule is None:
                    continue
                if why:
                    unsuited += why not in ("low stamina", "could not read stamina or power")
                    continue
                selected = self.select_order(im, row["name"], row["y"])
                if selected is None:
                    blocked += 1
                    continue
                im = selected
                ok, secs, cost = self.r.order(im)
                if not ok or secs is None or cost is None or cost <= 0:
                    blocked += 1
                elif row["stamina"] < cost:
                    self.cmd[rule["commander"]]["waiting_for"] = "low stamina"
                elif secs > rule["max_march_minutes"] * 60:
                    far += 1
                else:
                    self.travel_observations[normalized(row["name"]), x, y] = secs, self.now()
                    why, score = self.matchup(row, mob, self.r.target_power(im), cost, secs, self.r.encounter_difficulty(im))
                    if why:
                        unsuited += 1
                        self.cmd[rule["commander"]]["waiting_for"] = why
                        continue
                    rank = (score if score is not None else 0, -secs)
                    if best is None or rank > best[3]:
                        best = (row["name"], secs, rule["commander"], rank)
            if best or len(rows) < 3:
                break
            names = {r["name"] for r in rows}
            self.swipe(pt(243, 640), pt(243, 200))
            self.wait(1.5)
            im = self.shot()
            if {r["name"] for r in self.r.armies(im) if r["y"] < 640} <= names:
                break
        if best is None:
            self.tap(BACK, 2)
            return "range" if blocked else "far" if far else "skip" if unsuited else "busy"
        name, secs, who, _ = best
        # select it again and confirm the highlighted army is the intended one before sending
        im = self.shot()
        row = next((r for r in self.r.armies(im) if r["name"] == name), None)
        if row is None:
            self.log("The army list changed while choosing; not sending")
            self.tap(BACK, 2)
            return "error"
        im = self.select_order(im, name, row["y"])
        return self.commit_dispatch(im, mob, who, secs) if im is not None else "error"

    def select_order(self, frame, commander, y):
        def selected(im):
            if self.r.screen(im, fast=False) != "armies":
                return False
            return any(plain(row["name"]) == plain(commander) and self.highlighted(im, row["y"])
                       for row in self.r.armies(im))

        if selected(frame):
            return frame
        self.tap(pt(243, y + 75))
        return self.wait_for(selected, limit=2.5)

    def commit_dispatch(self, im, mob, commander, preview_seconds):
        if not available_commands(self.concurrency(), self.journal["marches"], self.journal["pending"]):
            return "pending"
        level, coordinates, name = mob
        if not name.strip() or self.r.screen(im, fast=False) != "armies" or self.r.sweep_target(im) != (level, list(coordinates)):
            return "error"
        selected = [row for row in self.r.armies(im) if self.highlighted(im, row["y"])]
        if len(selected) != 1 or plain(selected[0]["name"]) != plain(commander):
            return "error"
        row = selected[0]
        rule, reason = self.check_row(row, mob)
        ok, seconds, cost = self.r.order(im)
        defender_power = self.r.target_power(im)
        if (rule is None or reason or not ok or seconds is None or cost is None or cost <= 0
                or not 0 <= seconds <= rule["max_march_minutes"] * 60
                or abs(seconds - preview_seconds) > 30 or row["stamina"] < cost):
            return "error"
        difficulty = self.r.encounter_difficulty(im)
        reason, _ = self.matchup(row, mob, defender_power, cost, seconds, difficulty)
        if reason:
            return "skip"
        if self.plan.get("refill", {}).get("enabled"):
            readiness = self.qualify_refill(row["name"])
            if readiness:
                return readiness
            self.maintenance.invalidate_refill(self.plan["session_id"], self.revision, normalized(row["name"]))
        ready = time.perf_counter_ns()
        self.action_allowed()
        session_id = self.plan.get("session_id")
        sessions = deepcopy(self.journal["sessions"])
        prior_sessions = self.journal["sessions"]
        if session_id:
            session = sessions.setdefault(session_id, {"binding": self.binding, "started_at": self.now(),
                                                       "attempted_commanders": [], "reserved_stamina": 0, "totals": metrics()})
            session["reserved_stamina"] = session.get("reserved_stamina", 0) + cost
            name_key = normalized(row["name"])
            if name_key not in session["attempted_commanders"]:
                session["attempted_commanders"].append(name_key)
        intent = {"binding": self.binding, "plan_revision": self.revision, "plan_id": self.plan.get("plan_id"),
                  "commander": row["name"], "coordinates": list(coordinates), "level": level,
                  "mob": name, "stamina": row["stamina"], "cost": cost, "power": row["power"],
                  "march_seconds": seconds, "attempted_at": self.now(), "session_id": session_id,
                  "commander_level": row.get("level"), "defender_power": defender_power,
                  "observation_version": OBSERVATION_VERSION, "difficulty": difficulty,
                  "loss_reservation": self.plan.get("safety", {}).get("max_losses_per_battle", 0)}
        self.save_journal(intent, self.journal["receipts"], sessions)
        try:
            self.input(self.d.tap, *SEND, ready=ready)
        except ControlChanged:
            # action_allowed raised before the device input, so the reservation can be withdrawn.
            self.save_journal(None, self.journal["receipts"], prior_sessions)
            raise
        # Any device timeout or unfamiliar screen leaves the intent pending.
        self.log(f"Dispatch attempted for {commander} at {coordinates}; awaiting battle report")
        return "pending"

    def qualify_refill(self, commander):
        """Hand off only a candidate that passed the order, roster and encounter guards."""
        session_id = self.plan.get("session_id")
        if self.once or not session_id or not self.maintenance_driver or "refill" not in self.maintenance_driver.kinds:
            return "skip"
        key = normalized(commander)
        entry = self.maintenance.next_check(session_id, self.revision, "refill", key)
        if entry.get("reason") in ("army composition verified", "maintenance verified"):
            return None
        self.action_allowed()
        self.start_session()
        session = self.session()
        if session.get("verified_commanders", {}).get(key) != self.revision:
            sessions = deepcopy(self.journal["sessions"])
            scoped = sessions[session_id]
            scoped.setdefault("verified_commanders", {})[key] = self.revision
            reserved = scoped.setdefault("refill_reservations", [])
            if key not in reserved:
                reserved.append(key)
            self.save_journal(None, self.journal["receipts"], sessions)
        self.cmd.setdefault(commander, {})["waiting_for"] = "verified army refill preview"
        return "skip" if entry.get("at", 0) > self.now() else "maintenance"

    def save_journal(self, pending, receipts, sessions=None, marches=None):
        if sessions is None:
            sessions = self.journal["sessions"]
        if marches is None:
            marches = self.journal["marches"]
        journal = {"pending": pending, "receipts": receipts[-100:], "sessions": sessions, "marches": marches}
        write_json("dispatch.json", journal)
        self.journal = journal

    def wait_for_screen(self, expected, limit=5):
        return self.wait_for(lambda im: self.r.screen(im, fast=expected != "armies") == expected, limit)

    def wait_for(self, predicate, limit=5):
        started = time.perf_counter_ns()
        deadline = self.monotonic() + limit
        while True:
            attempted = self.monotonic()
            im = self.shot()
            if predicate(im):
                self.readiness_ms.append((time.perf_counter_ns() - started) / 1_000_000)
                return im
            if self.monotonic() >= deadline:
                return None
            self.action_allowed()
            interval = min(deadline, attempted + 0.025) - self.monotonic()
            if interval > 0:
                self._sleep(interval)

    @staticmethod
    def highlighted(im, y):
        """The chosen row has a bright cream border along its left edge."""
        h, w = im.shape[:2]
        c = im[int(fy(y + 20) * h):int(fy(y + 130) * h), max(0, int(fx(44) * w)):int(fx(53) * w)]
        return c.size > 0 and float(c.mean(axis=2).max(axis=1).mean()) > 150

    # -- battle reports
    def check_reports(self, pending=None):
        if pending is None:
            pending = self.journal["pending"]
        if pending is None or pending.get("binding") != self.binding:
            return False
        im = self.shot()
        screen = self.r.screen(im)
        if screen != "map" and self.r.battle_chart(im):
            self.tap(BATTLE_CHART_CLOSE)
            im = self.wait_for_screen("reports")
            screen = "reports" if im is not None else "other"
        if screen == "map" and not self.r.panel(im)[0]:
            self.tap(REPORTS)
            im = self.wait_for(lambda frame: self.r.screen(frame) == "reports" and self.report_rows(frame), limit=6)
        elif screen != "reports":
            return False
        if im is None:
            return False

        for y, result in self.report_rows(im):
            if not self.report_highlighted(im, y):
                previous = self.r.battle_detail(im)
                self.tap(pt(235, y + 24))
                im = self.wait_for(lambda frame: self.report_row_ready(frame, y, result, previous), limit=6)
                if im is None:
                    return False
            if not self.report_highlighted(im, y):
                continue
            battle = self.r.battle_detail(im)
            if self.matches_report(pending, battle):
                rewards, losses = self.r.battle_evidence(im)
                casualties = self.read_battle_chart(battle) if losses is None else None
                if casualties is not None:
                    losses = casualties["removed_from_army"]
                self.record_receipt(pending, battle, result, rewards, losses, casualties)
                return True
        return False

    def report_row_ready(self, frame, y, result, previous):
        if self.r.screen(frame) != "reports" or not self.report_highlighted(frame, y):
            return False
        if not any(abs(row_y - y) <= 10 and outcome == result for row_y, outcome in self.report_rows(frame)):
            return False
        battle = self.r.battle_detail(frame)
        return battle is not None and battle != previous

    def read_battle_chart(self, battle):
        self.tap(BATTLE_CHART)
        chart = self.wait_for(self.r.battle_chart, limit=6)
        if chart is None:
            return None
        casualties = self.r.battle_chart_losses(chart, battle)
        self.tap(BATTLE_CHART_CLOSE)
        restored = self.wait_for(lambda frame: self.r.battle_detail(frame) == battle, limit=6)
        return casualties if restored is not None else None

    def report_rows(self, im):
        outcomes = {"victory": "victory", "failure": "defeat", "defeat": "defeat", "draw": "draw"}
        rows = self.r.read(im, 65, 145, 438, 650)
        return [(y, outcomes[t.strip().lower()]) for t, x, y in rows if x < 300 and t.strip().lower() in outcomes]

    @staticmethod
    def report_highlighted(im, y):
        h, w = im.shape[:2]
        strip = im[int(fy(y - 10) * h):int(fy(y + 50) * h), int(fx(78) * w):int(fx(87) * w)]
        return strip.size > 0 and float(strip.mean(axis=2).max(axis=1).mean()) > 150

    def matches_report(self, pending, battle):
        if not battle or not (
            plain(battle["commander"]) == plain(pending["commander"])
            and battle["level"] == pending["level"]
            and battle["coordinates"] == pending["coordinates"]
            and pending["attempted_at"] <= battle["reported_at"] <= self.now() + 10
        ):
            return False
        return not any(
            receipt["binding"] == pending["binding"]
            and receipt["reported_at"] == battle["reported_at"]
            and receipt["coordinates"] == battle["coordinates"]
            and plain(receipt["commander"]) == plain(battle["commander"])
            for receipt in self.journal["receipts"]
        )

    def record_receipt(self, pending, battle, result, rewards, losses, casualties=None):
        receipt = {**pending, "reported_at": battle["reported_at"], "result": result,
                   "rewards": rewards, "losses": losses, "casualties": casualties}
        sessions = deepcopy(self.journal["sessions"])
        session_id = pending.get("session_id")
        commander = normalized(pending["commander"])
        if session_id in sessions:
            session = sessions[session_id]
            record_metrics(session["totals"], receipt)
            session.setdefault("verified_commanders", {})[commander] = pending["plan_revision"]
        remaining = [march for march in self.journal["marches"] if march != pending]
        unresolved = self.journal["pending"]
        self.save_journal(None if unresolved == pending else unresolved,
                          [*self.journal["receipts"], receipt], sessions, remaining)
        where = tuple(receipt["coordinates"])
        self.sent.append((receipt["reported_at"], receipt["commander"], receipt["level"], where))
        self.used[where] = self.now() + 1800
        self.cmd.setdefault(receipt["commander"], {"sweeps": 0})["sweeps"] += 1
        self.log(f"{result.capitalize()}: {receipt['commander']} against level {receipt['level']} at {where}")
        self.finished_once = self.once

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
        self.tap(pt(x, y))
        army_button = lambda frame: self.r.find_text(frame, r"^Army$", (149, 200, 1240, 502))
        settlement = self.wait_for(army_button, limit=8)
        at = army_button(settlement) if settlement is not None else None
        if not at:
            return False
        self.tap(pt(at[0], at[1] - 70))
        return self.wait_for(lambda frame: self.r.find_text(frame, r"^Outfit$", (1240, 760, 1438, 815)), limit=5) is not None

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
            self.swipe(pt(243, 640), pt(243, 250), 700)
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
                self.swipe(pt(1050, 690), pt(300, 690), 700)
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
                self.swipe(pos(now), pos(want[k]), 900)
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
            if job["commander"] in done or normalized(job["commander"]) in exclusions(self.plan):
                continue
            self.report(f"outfitting {job['commander']}")
            done[job["commander"]] = res = self.outfit(job)
            self.log(f"Outfit {job['commander']}: {res}")
            self.save_state()
            if self.stop_now():
                return
        self.st["outfit"] = {k: v for k, v in list(self.st["outfit"].items())[-5:]}

    # -- main loop
    def maintenance_roster(self):
        included, _ = selection_lists(self.plan)
        session = self.session()
        reserved = self.commander_reservations()
        session_id = self.plan.get("session_id")
        verified = {name for name, revision in session.get("verified_commanders", {}).items() if revision == self.revision}
        if session_id:
            verified.update(normalized(row["commander"]) for row in self.journal["receipts"]
                            if row["binding"] == self.binding and row.get("session_id") == session_id
                            and row.get("plan_revision") == self.revision)
        available = {name for name in included | verified if not roster_status(self.plan, reserved, name)
                     and not occupied(self.journal["marches"], commander=name)}
        return {"named": included & available, "verified_auto": (verified - included) & available, "reserved": reserved}

    def handle_maintenance(self):
        self.next_maintenance_check = None
        if self.maintenance.pending is not None:
            reason = self.maintenance.reconcile(self.maintenance_driver)
            self.report(reason)
            if self.maintenance.pending is not None or self.once:
                self.finished_once, self.exit_code = True, 1
            elif not self.maintenance_driver.return_to_sweep(self.action_allowed):
                self.report("maintenance receipt saved; sweep screen not verified")
                self.finished_once, self.exit_code = True, 1
            return True

        heal = self.plan.get("apothecary", {})
        enabled = {"refill": self.plan.get("refill", {}).get("enabled"),
                   "training": self.plan.get("training", {}).get("enabled"), "heal": heal.get("enabled"),
                   "owned_speedup": heal.get("enabled") and heal.get("speedups", {}).get("enabled")}
        kinds = {kind for kind, active in enabled.items() if active}
        troops_requested = bool(self.plan.get("troops"))
        if not kinds and not troops_requested:
            return False
        session_id = self.plan.get("session_id")
        driver = self.maintenance_driver
        reason = None
        if driver is None or not kinds <= driver.kinds:
            reason = "maintenance requested; qualified live adapter unavailable"
        elif self.once:
            reason = "maintenance requested; use continuous mode"
        elif not session_id:
            reason = "maintenance needs a session ID for durable budgets"
        elif troops_requested and "refill" not in kinds:
            reason = "troop policy requires qualified refill"
        if reason:
            self.report(reason)
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap(15)
            return True

        roster = self.maintenance_roster()
        subjects = {"refill": sorted(roster["named"]) + sorted(roster["verified_auto"]),
                    "training": self.plan.get("training", {}).get("queues", ()), "heal": (None,), "owned_speedup": (None,)}
        tasks = [(kind, subject) for kind in KINDS if kind in kinds for subject in subjects[kind]]

        def due(task):
            return self.maintenance.next_check(session_id, self.revision, *task).get("at", 0)

        inspected = False
        for kind, subject in sorted(tasks, key=due):
            if due((kind, subject)) > self.now():
                break
            inspected = True
            reason = self.maintenance.step(kind, self.plan, self.revision, driver, self.action_allowed,
                                           subject=subject, roster=roster)
            if self.maintenance.pending is not None:
                self.report(reason)
                self.finished_once, self.exit_code = True, 1
                return True
            if reason == "maintenance verified":
                break
        if inspected and not driver.return_to_sweep(self.action_allowed):
            self.report("maintenance check stopped; sweep screen not verified")
            self.finished_once, self.exit_code = True, 1
            return True
        self.next_maintenance_check = min((due(task) for task in tasks), default=None)
        return False

    def nap_until_work(self, seconds):
        if self.next_maintenance_check is not None:
            seconds = min(seconds, max(0, self.next_maintenance_check - self.now()))
        return self.nap(seconds)

    def cycle(self):
        self.reload()
        if self.plan_error or self.plan.get("paused"):
            self.report("invalid plan; paused" if self.plan_error else "paused")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self._sleep(3)
            return
        if self.maintenance.pending is not None:
            self.handle_maintenance()
            return
        pending = self.journal["pending"]
        if pending is not None:
            self.reconcile_dispatch(pending)
            return
        marches = self.journal["marches"]
        must_wait = False
        if any(march["binding"] != self.binding for march in marches):
            self.report("confirmed marches belong to another emulator")
            self.finished_once, self.exit_code = True, 1
            return
        if marches:
            oldest = min(marches, key=lambda march: march["eta_at"])
            if (self.once or self.now() >= oldest["eta_at"]) and self.now() >= self.next_report_check:
                self.next_report_check = self.now() + 10
                if self.check_reports(oldest):
                    self.report("battle verified")
                    return
            must_wait = not available_commands(self.concurrency(), marches, None) or self.once or self.now() > oldest["eta_at"] + 120
        self.start_session()
        self.restore_search()
        limit = self.cap_reason()
        if limit:
            self.next_maintenance_check = None
        if not limit and self.handle_maintenance():
            return
        if must_wait:
            self.report("waiting for confirmed marches")
            if self.once and self.now() > oldest["eta_at"] + 120:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap_until_work(5)
            return
        if limit:
            self.report(limit)
            self.finished_once = True
            return
        todo = self.pending_commands()
        if todo:
            self.run_commands(todo)
            return
        if not self.once:
            if self.plan.get("scan") and self.st.get("scan_done") != self.plan.get("plan_id"):
                self.scan()
                self.st["scan_done"] = self.plan.get("plan_id")
                self.save_state()
            self.do_outfits()
        rules = self.rules()
        if not rules:
            self.report("waiting for a plan")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap_until_work(15)
            return

        self.report("looking for a mob")
        for mob in self.candidates(rules):
            outcome = self.try_send(mob)
            if outcome == "pending":
                self.mark_idle(False)
                self.report("awaiting a matching battle report")
                self.save_search()
                return
            if outcome == "maintenance":
                self.report("qualified commander awaiting refill inspection")
                return
            if self.stop_now():
                return
            if outcome == "busy" and not self.once:
                self.hold(mob)
                return
            self.used[mob[1]] = self.now() + {"range": 7200, "far": 3600, "skip": 120}.get(outcome, 60)
            self.mark_idle(True)
            self.report()
        self.save_search()
        self.log("Nothing the plan allows is in reach right now.")
        self.report("no mobs in reach for this plan")
        if self.once or self.plan.get("scoring"):
            self.finished_once, self.exit_code = True, 1
        else:
            self.nap_until_work(60)

    def reconcile_dispatch(self, pending):
        if pending.get("binding") != self.binding:
            self.report("pending dispatch belongs to another emulator")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap(15)
            return
        age = self.now() - pending["attempted_at"]
        if self.concurrency() > 1 and age < 30:
            for observation in self.r.observed_sweeping_marches(self.shot()):
                if (normalized(observation["commander"]) == normalized(pending["commander"])
                        and observation["coordinates"] == pending["coordinates"]
                        and 0 <= observation["remaining_seconds"] <= pending["march_seconds"] + 10):
                    self.save_journal(None, self.journal["receipts"], marches=[
                        *self.journal["marches"], {**pending, "eta_at": self.now() + observation["remaining_seconds"]}])
                    self.report("march independently verified")
                    return
        first_check = min(30, pending["march_seconds"])
        if age < first_check:
            self.nap(min(10, first_check - age))
            return
        if self.check_reports():
            self.report("battle verified")
            return
        stale = age > pending["march_seconds"] + 120
        self.report("dispatch unverified; further sends blocked" if stale else "awaiting a matching battle report")
        if self.once and stale:
            self.finished_once, self.exit_code = True, 1
        else:
            self.nap(max(30, self.cfg["report_check_minutes"] * 60) if stale else 10)

    def candidates(self, rules):
        low = min(rule["min_level"] for rule in rules)
        high = max(rule["max_level"] for rule in rules)
        scoring = self.plan.get("scoring")
        if not scoring:
            self.low = low
            yield from self.find(high)
            return
        session_names = self.commander_reservations()
        history = [battle for battle in self.journal["receipts"] if battle["binding"] == self.binding
                   and not roster_status(self.plan, session_names, battle["commander"])]
        ranks = profitable_targets(scoring, history)
        levels = {}
        for (level, _), score in ranks.items():
            if low <= level <= high:
                levels[level] = max(score, levels.get(level, 0))
        for level in sorted(levels, key=levels.get, reverse=True):
            self.low = level
            for mob in self.find(level):
                if mob[0] == level and (level, normalized(mob[2])) in ranks:
                    yield mob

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
            wait_seconds = 120 if nobody else max(2, min(45, min(t, default=10)))
            if self.nap_until_work(wait_seconds):
                return
            if self.next_maintenance_check is not None and self.now() >= self.next_maintenance_check:
                return
            self.tap(MOB_CENTRED, 2)
            c = self.r.card(self.shot())
            if not c or c[1] != mob[1]:
                return                       # mob gone or view moved: search again
            out = self.try_send(mob)
            if out == "pending":
                self.report("awaiting a matching battle report")
            if out != "busy":
                return

    def run(self):
        self.log("Started. Press Ctrl+C here to stop, or set paused to true in plan.json.")
        fails = 0
        while not self.finished_once:
            if self.stop_requested():
                self.report("stopped")
                return 130
            try:
                if self.updated():
                    self._sleep(3)
                    self.log("The script was updated; restarting")
                    return 3                 # start.bat decides whether to restart
                self.cycle()
                fails = 0
            except ControlChanged:
                if self.stop_requested():
                    self.report("stopped")
                    return 130
                self.report("plan paused or changed")
                if self.once:
                    return 1
            except KeyboardInterrupt:
                self.log("Stopped.")
                self.report("stopped")
                return 130
            except Exception as e:
                fails += 1
                self.log(f"Problem: {e!r}")
                error_log = P("errors.log")
                if os.path.exists(error_log) and os.path.getsize(error_log) > 1_000_000:
                    os.replace(error_log, P("errors.log.1"))
                with open(error_log, "a", encoding="utf-8") as f:
                    f.write(traceback.format_exc() + "\n")
                self.report("error, retrying")
                if self.once and fails >= 3:
                    return 1
                self._sleep(min(120, 5 * fails))
        return self.exit_code


MOB_CENTRED = pt(945, 425)      # backing out of Choose Army leaves the mob here


def recognition_frame(im, width=None):
    if not width:
        return im
    h, w = im.shape[:2]
    if w > width:
        return cv2.resize(im, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
    return im


def check(dev, r, ocr_width=None):
    im = recognition_frame(dev.shot(), ocr_width)
    cv2.imwrite(P("check.jpg"), im)
    info = {"adb": dev.adb, "emulator": dev.serial, "game": dev.package, "display": dev.display,
            "picture": [dev.w, dev.h], "screen": r.screen(im), "text": [t for t, _, _ in r.read(im)]}
    write_json("check.json", info)
    print(json.dumps({k: v for k, v in info.items() if k != "text"}, indent=1))
    print("OK: the game map was recognised." if info["screen"] == "map" else
          "Connected, but the game map was not recognised. Open the game on the world map and run this again.")


def show_status(watch=False):
    previous = None
    while True:
        report = read_object(P("report.json"), {})
        if report != previous:
            print(f"{report.get('updated', '')}  {report.get('state', 'No local run recorded')}")
            if report.get("plan_error"):
                print(f"Plan error: {report['plan_error']}")
            session = report.get("verified_session", {})
            print(f"Verified sweeps: {session.get('completed', 0)}  {session.get('outcomes', {})}")
            for name, value in report.get("premium_from_sweeps", {}).items():
                print(f"{name}: {value['known_total']} verified  ({value['unreadable_receipts']} unreadable reports)")
            for name, army in report.get("sweeping", {}).items():
                print(f"{name}: {army.get('waiting_for') or 'no recorded block'}")
            if report.get("pending_dispatch"):
                pending = report["pending_dispatch"]
                print(f"Awaiting verification: {pending['commander']} at {pending['coordinates']}")
            if report.get("confirmed_marches"):
                print(f"Confirmed active marches: {len(report['confirmed_marches'])}")
            maintenance = report.get("maintenance", {})
            if pending := maintenance.get("pending"):
                subject = pending.get("commander") or pending.get("queue_id")
                print(f"Maintenance awaiting verification: {pending['kind']} ({subject})")
            now = time.time()
            for kind, checks in maintenance.get("scheduled_checks", {}).items():
                for subject, check in checks.items():
                    remaining = max(0, check["at"] - now)
                    label = f"{kind} ({subject})" if subject else kind
                    print(f"Maintenance {label}: {check['reason']} | next check in {remaining:.0f}s")
            sys.stdout.flush()
            previous = report
        if not watch:
            return 0
        time.sleep(1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the local RTW mob sweeper.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Read the current Android screen without tapping")
    modes.add_argument("--dry-run", action="store_true", help="Validate the local plan without connecting to Android")
    modes.add_argument("--once", action="store_true", help="Attempt at most one sweep and verify its battle report")
    modes.add_argument("--status", action="store_true", help="Read local status without connecting to the emulator")
    modes.add_argument("--watch-status", action="store_true", help="Refresh local status without connecting to the emulator")
    modes.add_argument("--inspect-maintenance", action="store_true", help="Read an open Barracks, Conscript, Apothecary, or Outfit screen without tapping")
    modes.add_argument("--inspect-battle", action="store_true", help="Read the open battle report or casualty chart without tapping")
    parser.add_argument("--allow-commands", action="store_true", help="Enable legacy commands.json inputs in continuous mode")
    args = parser.parse_args(argv)
    if args.allow_commands and (args.once or args.check or args.dry_run or args.status or args.watch_status or args.inspect_maintenance or args.inspect_battle):
        parser.error("--allow-commands requires continuous mode")
    try:
        if args.status or args.watch_status:
            return show_status(args.watch_status)
        if args.dry_run:
            plan = load_plan()
            print(json.dumps({**plan, "paused": plan.get("paused", False),
                              "sweep": plan.get("sweep", [])}, indent=2))
            return 0
        cfg = load_config()
        if args.inspect_battle:
            dev = Device(cfg)
            reader = Reader()
            frame = recognition_frame(dev.shot(), cfg.get("ocr_width"))
            if reader.battle_chart(frame):
                result = {"panel": "battle_chart", "casualties": reader.battle_chart_losses(frame)}
            else:
                detail = reader.battle_detail(frame)
                if detail is None:
                    print("Open a battle report or its Total chart first. No input was sent.")
                    return 1
                rewards, losses = reader.battle_evidence(frame)
                result = {"panel": "battle_report", "identity": detail,
                          "rewards": rewards, "explicit_losses": losses}
                if tooltip := reader.open_experience_tooltip(frame):
                    result["open_experience_tooltip"] = tooltip
            print(json.dumps(result, indent=2))
            return 0
        if args.inspect_maintenance:
            dev = Device(cfg)
            reader = Reader()
            observed = reader.maintenance_status(recognition_frame(dev.shot(), cfg.get("ocr_width")))
            if observed is None:
                print("Open the Barracks, Conscript, Apothecary, or Outfit screen inside Android first. No input was sent.")
                return 1
            print(json.dumps(observed, indent=2))
            return 0
        if args.check:
            print("Connecting to the emulator for a read-only screen check...", flush=True)
            check(Device(cfg), Reader(), cfg.get("ocr_width"))
            return 0
        with runner_lock(P("runner.lock")):
            print("Connecting to the emulator and loading local text recognition...", flush=True)
            dev = Device(cfg)
            return Sweeper(dev, Reader(), cfg, once=args.once, commands=args.allow_commands).run()
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Sweeper stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
