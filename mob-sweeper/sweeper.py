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
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json, logging, os, re, sys, time, traceback
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import uuid4
from control import DEFAULT_CONFIG as CONFIG
from control import (ControlChanged, InputNotInvoked, ObserverUnavailable, action_status_lines, atomic_json,
                     launch_identity, read_object, reported_actions, runner_lock, runner_source, runner_source_times,
                     validate_config, validate_plan)

SOURCE_FOLDER = Path(__file__).resolve().parent
SOURCE_AT_IMPORT = runner_source_times(SOURCE_FOLDER)

import cv2, numpy as np
from decision_evidence import MAX_EXAMINED_REGIONS
from emulator import Device
from forts import (Fort, FortMoveOrigin, FortMoveQuote, FortTransferJournal, Transfer, TransferObservation,
                   configured_coordinates)
from maintenance_flow import KINDS, MaintenanceFlow, native_refill_enabled, return_job_identity
from navigation import (PENDING_MAINTENANCE_BACK, LOCAL_BACK_SCENES, LOCAL_TITLES, NavigationView, conscript_discard, has_modal_title, modal_title,
                        recognized_recovery_transition)
from overnight_telemetry import telemetry_lines
from policy import (LEGACY_DIFFICULTY_MODE, OBSERVATION_VERSION, REWARDS, VERIFIED_DIFFICULTIES, available_commands,
                    comparable_reports, configured_sweep_rules, encounter_allowed, encounter_mode, exclusions, historical_gate,
                    metrics, normalized, occupied, outbound_marches, profitable_targets, record_metrics, reward_rates,
                    reward_totals, roster_status, selection_lists, sweep_target_block, target_commander_allowed,
                    target_commander_allowlist,
                    target_score, troop_key)
from troop_catalog import COMMAND_UNITS_PER_POINT, TEST5_BUILD, load_test5_catalog

HERE = os.path.dirname(os.path.abspath(__file__))
P = lambda n: os.path.join(HERE, n)


def write_json(name, data):
    atomic_json(P(name), data)


def load_config(path=None):
    saved = read_object(P("config.json") if path is None else path, {}, required=path is not None)
    return {**CONFIG, **validate_config(saved)}


def load_plan(path=None):
    return validate_plan(read_object(P("plan.json") if path is None else path, {}, required=path is not None))


def plan_revision(plan):
    content = json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def verify_startup_source(expected_revision, *, verify_origin=False):
    source = runner_source(SOURCE_FOLDER, expected_revision, verify_origin=verify_origin)
    launch = os.environ.get("RTA_LAUNCH_SOURCE")
    if launch is not None and launch_identity(source) != json.loads(launch):
        raise ControlChanged("Runner source, checkout, or executable differs from the open RTA launcher")
    if runner_source_times(SOURCE_FOLDER) != SOURCE_AT_IMPORT:
        raise ControlChanged("RTA source changed during startup")
    return source


plain = normalized


# ---------------------------------------------------------------- screen reading
# Positions were measured on a 1456x819 picture whose game area was x 18-1438, y 23-819.
fx = lambda x: (x - 18) / 1420
fy = lambda y: (y - 23) / 796
pt = lambda x, y: (fx(x), fy(y))
BACK, CASTLE, SEARCH, MOBS, REPORTS = pt(80, 55), pt(62, 165), pt(147, 153), pt(214, 80), pt(1396, 525)
BATTLE_CHART, BATTLE_CHART_CLOSE = pt(1228, 692), pt(1368, 120)
MOB_TAB = pt(67, 181)
PLUS = pt(595, 437)
SL_LEFT, SL_RIGHT, MINUS, GO = pt(370, 437), pt(575, 437), pt(342, 437), pt(469, 535)
LOCAL_SEARCH_PANS = (
    (pt(955, 407), pt(685, 489)),
    (pt(685, 489), pt(955, 407)),
    (pt(776, 340), pt(846, 574)),
    (pt(846, 574), pt(776, 340)),
)
MOB, SWEEP, SEND, GROUND = pt(1022, 425), pt(1190, 424), pt(1358, 743), pt(760, 640)
ICONS = [pt(60, 366), pt(60, 445), pt(60, 525)]
MARCH_SHORTCUT_TIMER_BOX = (71, 300, 186, 789)
MARCH_SHORTCUT_ROW_TOLERANCE = 8
MARCH_SHORTCUT_TIMER_TOLERANCE = 3
REPORT_RETURN_WINDOW = 18
MAX_MAINTENANCE_VISIT = 32
SEARCH_RETRY_SECONDS = 60
EMPTY_SEARCH_STATUS = "search verified empty within the requested levels"
TROOP_COUNT_MAX_OFFSET, ARMY_READER_BOTTOM = 147, 800
ARMY_TROOP_NUMBER = r"0|[1-9][0-9]*(?:[,.][0-9]{3})*"
ARMY_GROUPED_TROOP_NUMBER = r"[1-9][0-9]{0,2}[,.][0-9]{3}"
ARMY_THREE_TROOP_SLOTS = ((190, 266), (270, 351), (353, 436))
SWEEP_HEADING_BOX = (880, 35, 1040, 84)
MOVE_HEADING_BOX = (840, 24, 1080, 67)
FORT_MOVE_CONFIRM = (907 / 960, 493 / 540)
# The Move-only fort-and-arrow glyph, sampled independently of its gold square.
FORT_MOVE_GLYPH = np.array([[pixel == "#" for pixel in row] for row in (
    ".##..###..##...#....", ".##########...###...", ".##########.######..",
    ".##############.....", ".........###........", ".........#..........",
    "...######...........", "...#####............", "...####.............",
    "...####.............", "....#...............", "....................",
    "....................", "....................", "....................",
    "....................", "....................",
)])
MOB_CARD_HEADING_BOX = (558, 139, 830, 169)
INCOMING_MARCH = object()
BACK_ICON_GOLD_ROWS = (
    (4, 24), (4, 28), (6, 29), (7, 14), (9, 13), (10, 13), (11, 13), (13, 14),
)
BACK_ICON_HOOK_ROWS = (
    (20, 30), (23, 30), (25, 31), (26, 31), (27, 31), (27, 31), (28, 31),
    (28, 30), (27, 30), (27, 29), (26, 28), (26, 27),
)


def battle_report_rows(tokens, *, left_column=True):
    outcomes = {"victory": "victory", "failure": "defeat", "defeat": "defeat", "draw": "draw"}
    return [(y, outcomes[label]) for text, x, y in tokens
            if (not left_column or x < 300) and (label := text.strip().casefold()) in outcomes]


class Reader:
    examined_regions = None
    shared_order_ocr = False
    fast_report_ocr = False
    scene_ocr = None
    checkpoint = None

    @staticmethod
    def visible_back_control(im, *, left_edge=.015):
        """Recognize the gold hooked Back icon in the game navigation header."""
        if not isinstance(im, np.ndarray) or im.ndim != 3:
            return None
        height, width = im.shape[:2]
        left, top = round(left_edge * width), round(.012 * height)
        right, bottom = round((left_edge + .059) * width), round(.075 * height)
        crop = im[top:bottom, left:right]
        if not crop.size:
            return None
        colors = cv2.cvtColor(cv2.resize(crop, (36, 24), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
        gold = cv2.inRange(colors, (10, 45, 145), (46, 255, 255)) > 0
        expected = np.zeros_like(gold)
        for first_row, strokes in ((3, BACK_ICON_GOLD_ROWS), (6, BACK_ICON_HOOK_ROWS)):
            for y, (start, end) in enumerate(strokes, first_row):
                expected[y, start:end] = True
        if np.count_nonzero(gold & expected) < .72 * np.count_nonzero(gold | expected):
            return None
        return (left + right) / (2 * width), (top + bottom) / (2 * height)

    @staticmethod
    def recovery_header(im):
        """Use the title area away from the Back icon and changing map content."""
        height, width = im.shape[:2]
        crop = im[round(.015 * height):round(.14 * height), round(.087 * width):round(.46 * width)]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (96, 24), interpolation=cv2.INTER_AREA)

    def __init__(self, inference_threads=None, fast_scene=True, shared_order_ocr=False, fast_report_ocr=False):
        logging.disable(logging.WARNING)
        from rapidocr import RapidOCR
        self.inference_threads = inference_threads
        self.shared_order_ocr = shared_order_ocr
        self.fast_report_ocr = fast_report_ocr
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

    def invalidate_frame(self):
        self.frame = None
        self.crops.clear()

    def invalidate(self):
        self.invalidate_frame()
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

    def use_frame(self, im):
        if self.checkpoint is not None:
            self.checkpoint()
        if im is not self.frame:
            self.frame = im
            self.crops.clear()

    def _read(self, im, x0, y0, x1, y1, *, scene=False):
        self.use_frame(im)
        area = x0, y0, x1, y1
        key = area, scene
        if key not in self.crops:
            self.crops[key] = self._recognize(im, *area, scene=scene)
        if self.examined_regions is not None:
            self.record_ocr_region(im, area, "OCR", int)
        return self.crops[key]

    @contextmanager
    def collect_examined_regions(self):
        previous = self.examined_regions
        collected = {}
        self.examined_regions = collected
        try:
            yield collected
        finally:
            self.examined_regions = previous

    def record_ocr_region(self, im, box, name, round_pixel):
        height, width = im.shape[:2]
        left, top, right, bottom = box
        left, right = max(0, round_pixel(fx(left) * width)), min(width, round_pixel(fx(right) * width))
        top, bottom = max(0, round_pixel(fy(top) * height)), min(height, round_pixel(fy(bottom) * height))
        if left < right and top < bottom:
            self.record_examined_region(name, (left, top, right, bottom))

    def record_examined_region(self, name, rectangle):
        regions = self.examined_regions
        if regions is not None and rectangle is not None and len(regions) < MAX_EXAMINED_REGIONS:
            regions[(name, *rectangle)] = None
    def _recognize(self, im, x0, y0, x1, y1, *, scene=False):
        h, w = im.shape[:2]
        a, b = max(0, int(fx(x0) * w)), max(0, int(fy(y0) * h))
        crop = im[b:int(fy(y1) * h), a:int(fx(x1) * w)]

        def recognize():
            scale = 1456 / w if 1456 / w > 1.05 else 1.0
            image = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC) if scale != 1 else crop
            reading = self.infer(image, detect=True, scene=scene)
            return [(text, (float(box[:, 0].mean()) / scale + a) / w * 1420 + 18,
                     (float(box[:, 1].mean()) / scale + b) / h * 796 + 23)
                    for box, text in zip(reading.boxes, reading.txts)] if reading.txts else []

        return self.reuse_exact_crop(("tokens", h, w, x0, y0, x1, y1, scene), crop, recognize)

    def reuse_exact_crop(self, key, crop, recognize):
        """An identical crop can reuse its text, even on a newly acquired frame."""
        previous_crops = getattr(self, "previous_crops", None)
        if previous_crops is None or crop.nbytes > 512 * 1024:
            return recognize()
        fingerprint = hashlib.blake2s(crop.tobytes(), digest_size=8).digest()
        key = key, fingerprint
        previous = previous_crops.get(key)
        if previous is not None and np.array_equal(crop, previous[0]):
            previous_crops.move_to_end(key)
            self.ocr_cache_hits += 1
            return previous[1]
        result = recognize()
        previous_crops[key] = crop.copy(), result
        if len(previous_crops) > 24:
            previous_crops.popitem(last=False)
        return result

    def infer(self, image, *, detect=False, scene=False):
        if self.checkpoint is not None:
            self.checkpoint()
        started = time.perf_counter()
        engine = self.scene_ocr if scene else self.ocr
        result = engine(image, use_det=detect, use_cls=False, use_rec=True)
        self.ocr_seconds += time.perf_counter() - started
        self.ocr_calls += 1
        if self.checkpoint is not None:
            self.checkpoint()
        return result

    @staticmethod
    def num(t):
        d = re.sub(r"\D", "", t)
        return int(d) if d else None

    def local_page_title(self, im):
        """Read the entire left-hand page title, including the longer building names."""
        return self.read_fixed_line(im, (115, 23, 365, 92))

    def local_navigation_heading(self, im):
        local = self.local_page_title(im)
        if local == "Choose Army" or local in LOCAL_TITLES:
            return local
        if (self.read_fixed_line(im, (665, 207, 822, 241), minimum_score=.95) == "Main Hall"
                and self.read_fixed_line(im, (884, 190, 1053, 231), minimum_score=.95) == "Apothecary"):
            return "Settlement"
        return None

    def native_tip_visible(self, im):
        return self.read_fixed_line(im, (667, 212, 793, 277), minimum_score=.96) == "Tip"

    def navigation_still_closing(self, im, source):
        """A surviving source heading can keep an issued Back or Close pending."""
        if source == "conscript exit":
            return self.native_tip_visible(im)
        if source == "armies":
            return self.army_order_footer_visible(im) or self.local_page_title(im) == "Choose Army"
        if (source not in LOCAL_BACK_SCENES or self.visible_back_control(im) is not None
                or self.overworld_modal_close(im) is not None):
            return False
        heading = self.local_navigation_heading(im)
        return heading is not None and heading.lower() == source

    def navigation_view(self, im, scene):
        """Read exact local controls before asking for the broader scene."""
        if self.native_tip_visible(im):
            return self.local_navigation_view(im, None, modal_visible=True)
        if title := self.overworld_modal(im):
            action = "close treatment speedup" if title == "treatment speedup" else "close native map panel"
            return NavigationView(title, action, self.overworld_modal_close(im))
        back = self.visible_back_control(im)
        if back is None and (atlas_back := self.strategic_map_back(im)) is not None:
            return NavigationView("strategic map", "back", atlas_back)
        if local := self.local_navigation_heading(im):
            if local == "Choose Army":
                return NavigationView("armies", "back", back)
            return self.local_navigation_view(im, back, local)
        scene = scene() if callable(scene) else scene
        if scene in ("map", "search", "other search") and self.army_order_footer_visible(im):
            return NavigationView("closing order")
        if scene == "map":
            sidebar = {title.strip() for title, _, _ in self.read(im, 115, 24, 313, 206, scene=self.scene_ocr is not None)}
            if sidebar & {"Mobs", "Wood", "Stone", "Ore", "Grain"}:
                return NavigationView("search menu", "close search", pt(900, 560))
            return NavigationView("map")
        if scene in ("search", "other search"):
            return NavigationView(scene, "close search", pt(900, 560))

        if scene == "armies":
            return NavigationView(scene, "back", back)
        if scene == "reports":
            if self.battle_chart(im):
                return NavigationView("battle chart", "close chart", BATTLE_CHART_CLOSE)
            return NavigationView(scene, "back", back)

        return self.local_navigation_view(im, back)

    def strategic_map_back(self, im):
        """Recognize the atlas by its displaced Back and its native coordinate toolbar."""
        back = self.visible_back_control(im, left_edge=.003)
        if back is None:
            return None
        fields = [text.strip() for text, _, _ in sorted(self.read(im, 690, 744, 1450, 796), key=lambda item: item[1])]
        if (len(fields) == 4 and fields[0] == "Display Content" and fields[3] == "Go"
                and all(re.fullmatch(r"[0-9]{1,4}", field) for field in fields[1:3])):
            return back
        return None

    def local_navigation_view(self, im, back, local=None, *, modal_visible=False):
        modal_heading = modal_visible or (local is not None and has_modal_title(self.read(im, 415, 195, 1045, 295)))
        if local is not None and local != "Conscript" and not modal_heading:
            return NavigationView(local.lower(), "back", back)
        center = self.read(im, 415, 185, 1045, 610)
        discard = conscript_discard(center)
        if discard is not None:
            return NavigationView("conscript exit", "discard draft", pt(*discard))
        if modal_heading or modal_title(center):
            return NavigationView("blocked modal")
        if local is not None:
            return NavigationView(local.lower(), "back", back)
        if self.battle_chart(im):
            return NavigationView("battle chart", "close chart", BATTLE_CHART_CLOSE)
        if self.treatment_speed_inventory(im) is not None:
            return NavigationView("treatment speedup", "close treatment speedup", (1217 / 1280, 91 / 720))
        known = LOCAL_TITLES & {text.strip() for text, _, _ in self.read(im, 115, 23, 550, 102)}
        if len(known) == 1:
            return NavigationView(next(iter(known)).lower(), "back", back)
        if self.outfit_reserve_status(im) is not None:
            return NavigationView("outfit", "back", back)
        if back is not None:
            city = {label.strip() for label, _, _ in self.read(im, 40, 705, 340, 819, scene=self.scene_ocr is not None)}
            if {"Build", "Barracks"} <= city or self.find_text(im, r"^Main Hall$", (600, 168, 900, 263)) is not None:
                return NavigationView("settlement", "back", back)
        return NavigationView("unknown", "back", back) if back is not None else NavigationView("unknown")

    def screen(self, im, *, fast=True):
        """Which screen is this?"""
        top_box, menu_box = (100, 25, 1100, 95), (850, 790, 1300, 819)
        if fast and self.scene_ocr is not None:
            fixed = self.fixed_screen_heading(im)
            if fixed is not None:
                return fixed
            title = " ".join(t for t, _, _ in self.read(im, *top_box, scene=True))
            if re.search(r"\bNotification\b", title):
                return "reports"
            if "Choose Army" not in title and self.world_map_menu_visible(im):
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

    def fixed_screen_heading(self, im):
        title = self.read_fixed_line(im, (110, 26, 365, 82), scale=2)
        return {"Choose Army": "armies", "Notification": "reports",
                "Apothecary": "other", "Barracks": "other"}.get(title)

    def fixed_map_toolbar_visible(self, im):
        return self.read_fixed_line(im, (1065, 790, 1290, 819)) == "Commander Mathom"

    def world_map_menu_visible(self, im):
        if self.fixed_map_toolbar_visible(im):
            return True
        menu = " ".join(t for t, _, _ in self.read(im, 850, 790, 1300, 819, scene=self.scene_ocr is not None))
        return len(set(re.findall(r"\b(?:Items|Commander|Mathom|Warband)\b", menu))) >= 2

    def land_overview_entry(self, im):
        """Locate the native occupied-land counter on the verified world map."""
        counters = []
        for label, x, y in self.read(im, 725, 48, 970, 114):
            match = re.fullmatch(r"\s*(\d{1,3})\s*/\s*(\d{1,3})\s*", label)
            if match is not None:
                used, maximum = map(int, match.groups())
                if 0 <= used <= maximum and maximum > 0:
                    counters.append((x, y))
        return pt(*counters[0]) if len(counters) == 1 else None

    def land_overview_title(self, im):
        return self.overworld_modal(im) == "land overview"

    def owned_fort_catalog(self, im, owner, home):
        if not owner or home is None or not self.land_overview_title(im):
            return None
        owners = [label.strip() for label, _, _ in self.read(im, 610, 145, 847, 188)]
        homes = [self.land_overview_point(label) for label, _, _ in self.read(im, 630, 315, 826, 362)]
        if owners != [owner] or homes != [home]:
            return None
        headings = [match for label, _, _ in self.read(im, 59, 368, 220, 415)
                    if (match := re.fullmatch(r"Fort\s+(\d+)", label.strip())) is not None]
        if len(headings) != 1:
            return None
        count = int(headings[0][1])
        rows = []
        tokens = self.read(im, 395, 418, 1285, 671)
        for start, end in ((395, 630), (730, 950), (1060, 1285)):
            column = [(label.strip(), x, y) for label, x, y in tokens if start <= x < end]
            for label, x, y in column:
                base = self.land_overview_point(label)
                if base is None:
                    continue
                names = [name for name, _, baseline in column
                         if name and not self.land_overview_point(name) and 18 <= y - baseline <= 42]
                if len(names) == 1:
                    rows.append({"name": names[0], "base": base, "point": pt(x, y), "access": "owned"})
        if len({row["base"] for row in rows}) != len(rows) or len(rows) > count:
            return None
        return {"count": count, "complete": len(rows) == count, "visible_forts": rows}

    def owned_fort_controls(self, im, name, owner, base, *, catalog_owner_verified=False):
        """Read the selected fort's own slots and Move control beside its matching details."""
        tokens = self.read(im, 120, 132, 680, 720)
        identity = self.fort_card_geometry(tokens, name, base)
        if identity is None:
            return None
        level_x, title_y, coordinate_y = identity
        height = coordinate_y - title_y
        if 275 <= height <= 440:
            owners = [label.strip() for label, x, y in tokens
                      if 65 <= level_x - x <= 270 and 70 <= y - title_y <= 128]
            if owners != [owner]:
                return None
            slot_labels = [label.strip() for label, x, y in tokens
                           if 90 <= level_x - x <= 270 and 132 <= y - title_y <= 183]
        elif catalog_owner_verified and 172 <= height <= 224:
            # The narrow slot crop follows the card's level label and excludes the flag.
            x, y = round(level_x), round(title_y)
            slot_labels = [self.read_fixed_line(im, (x - 228, y + 33, x - 166, y + 74), minimum_score=.90, scale=2)]
        else:
            return None
        if len(slot_labels) != 1 or not (slots := re.fullmatch(r"(\d{1,2})\s*/\s*(\d{1,2})", slot_labels[0] or "")):
            return None
        occupied_slots, capacity = map(int, slots.groups())
        if not 0 <= occupied_slots <= capacity or capacity == 0:
            return None
        # The native card changes height with the slot rows. Fully upgraded forts can
        # show Move on its own, where the stacked Upgrade and Move buttons are absent.
        moves = [(x, y) for label, x, y in self.read(im, 880, 350, 1140, 516)
                 if label.strip() == "Move" and 942 <= x <= 1105 and 365 <= y <= 503]
        return {"occupied_slots": occupied_slots, "capacity": capacity,
                "move": pt(*moves[0]) if len(moves) == 1 else None}

    @staticmethod
    def fort_name_matches(label, name):
        """Allow the native fort list/detail OCR I/l difference only under the same tile identity."""
        label = label.strip()
        if label == name:
            return True
        if len(label) != len(name):
            return False
        differences = [(left, right) for left, right in zip(label, name) if left != right]
        return len(differences) == 1 and set(differences[0]) == {"I", "l"}

    def fort_card_geometry(self, tokens, name, base):
        """Bind the card's native levels and coordinate row even when the panel shifts."""
        titles = [(x, y) for label, x, y in tokens if 145 <= y <= 325 and self.fort_name_matches(label, name)]
        levels = [(x, y) for label, x, y in tokens if re.fullmatch(r"Lv\.\s*\d+", label.strip())]
        headers = [(level_x, title_y) for title_x, title_y in titles for level_x, level_y in levels
                   if 60 <= level_x - title_x <= 290 and abs(level_y - title_y) <= 12]
        if len(headers) != 1:
            return None
        level_x, title_y = headers[0]
        coordinates = [(point, y) for label, x, y in tokens
                       if 65 <= level_x - x <= 270 and 435 <= y <= 675
                       and (point := self.land_overview_point(label)) is not None]
        if len(coordinates) != 1 or coordinates[0][0] != base:
            return None
        return level_x, title_y, coordinates[0][1]

    def stationed_fort_commander(self, im, name, owner, base, commander):
        """Require an exact army label inside the owned fort card's garrison band."""
        controls = self.owned_fort_controls(im, name, owner, base, catalog_owner_verified=True)
        if not controls or not controls["occupied_slots"] or not self.world_map_menu_visible(im):
            return False
        tokens = self.read(im, 120, 132, 680, 720)
        geometry = self.fort_card_geometry(tokens, name, base)
        if geometry is None:
            return False
        level_x, title_y, coordinate_y = geometry
        if coordinate_y - title_y < 275:
            return False
        return sum(normalized(self.commander_label(label)) == normalized(commander)
                   for label, x, y in tokens
                   if -30 <= level_x - x <= 248 and title_y + 184 <= y < coordinate_y - 15) == 1

    def stationed_fort_portrait(self, im, name, owner, base):
        """Link the already identified movement card to one visible garrison portrait."""
        controls = self.owned_fort_controls(im, name, owner, base, catalog_owner_verified=True)
        if not controls or not controls["occupied_slots"] or not self.world_map_menu_visible(im):
            return False
        geometry = self.fort_card_geometry(self.read(im, 120, 132, 680, 720), name, base)
        if geometry is None:
            return False
        level_x, title_y, coordinate_y = geometry
        if coordinate_y - title_y < 275:
            return False
        gray = cv2.resize(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY), (640, 360), interpolation=cv2.INTER_AREA)
        face = gray[67:85, 483:498]
        if face.std() < 8:
            return False
        templates = [cv2.resize(face, (width, height), interpolation=cv2.INTER_AREA)
                     for width in range(8, 13) for height in range(11, 16)]
        scores = []
        for slot in range(controls["capacity"]):
            column, row = slot % 3, slot // 3
            center_x, center_y = level_x - 225 + 95 * column, title_y + 225 + 91 * row
            if center_y + 27 >= coordinate_y:
                continue
            x, y = round(fx(center_x) * 640), round(fy(center_y) * 360)
            portrait = gray[y - 13:y + 14, x - 13:x + 14]
            if portrait.shape != (27, 27) or portrait.std() < 7:
                continue
            scores.append(max(float(cv2.matchTemplate(portrait, template, cv2.TM_CCOEFF_NORMED).max())
                              for template in templates))
        scores.sort(reverse=True)
        return bool(scores and scores[0] >= .90 and (len(scores) == 1 or scores[0] - scores[1] >= .08))

    def fort_move_destination(self, im, name, base):
        """Recognize the named destination on an exact native Move screen."""
        return self.fort_move_marker(im, name, base) is not None

    def fort_move_marker(self, im, name, base):
        heading = self.read_fixed_line(im, MOVE_HEADING_BOX)
        if heading != "Move":
            # The native map toolbar is conclusive only while the Army controls are absent.
            if heading == "Sweep" or (
                self.visible_back_control(im) is None
                and self.fixed_map_toolbar_visible(im)
                and self.local_page_title(im) != "Choose Army"
            ):
                return None
            labels = [label.strip() for label, _, _ in self.read(im, 840, 1, 1080, 67)]
            if labels != ["Move"]:
                return None
        if not self.army_screen(im):
            return None
        marker = self.read(im, 770, 245, 1145, 394)
        titles = [(x, y) for label, x, y in marker if self.fort_name_matches(label, name)]
        points = [(point, x, y) for label, x, y in marker
                  if (point := self.land_overview_point(label)) is not None]
        if len(titles) != 1 or len(points) != 1:
            return None
        title_x, title_y = titles[0]
        point, point_x, point_y = points[0]
        if point == base and abs(point_x - title_x) <= 55 and 12 <= point_y - title_y <= 52:
            return pt(point_x, point_y)
        return None

    def fort_move_quote(self, im, name, base):
        """Read the native movement quote and its own final control on the current frame."""
        self.use_frame(im)
        key = "fort_move_quote", name, base
        if key not in self.crops:
            self.crops[key] = self.read_fort_move_quote(im, name, base)
        return self.crops[key]

    def read_fort_move_quote(self, im, name, base):
        if not self.fort_move_confirm_visible(im) or self.overworld_modal_close(im) is not None:
            return None
        marker = self.fort_move_marker(im, name, base)
        if marker is None or not self.fort_preview_route_visible(im, marker):
            return None
        labels = self.read(im, 880, 665, 1080, 815)
        if sum(label.strip() == "Requires" and 686 <= y <= 720 for label, _, y in labels) != 1:
            return None
        cost = [match for label, _, y in labels if 721 <= y <= 762
                and (match := re.fullmatch(r"([0-9]{1,3})/([0-9]{1,3})", label.strip()))]
        timer = [match for label, _, y in labels if 765 <= y <= 808
                 and (match := re.fullmatch(r"([0-9]{2}):([0-5][0-9]):([0-5][0-9])", label.strip()))]
        if len(cost) != 1 or len(timer) != 1:
            return None
        spend, available = map(int, cost[0].groups())
        hours, minutes, seconds = map(int, timer[0].groups())
        travel = hours * 3600 + minutes * 60 + seconds
        if 0 <= spend <= available and travel > 0:
            return FortMoveQuote(FORT_MOVE_CONFIRM, travel, spend, available)
        return None

    def fort_move_confirm_visible(self, im):
        if not self.order_button_is_gold(im):
            return False
        h, w = im.shape[:2]
        glyph = im[round(472 * h / 540):round(521 * h / 540), round(878 * w / 960):round(936 * w / 960)]
        sample = cv2.resize(glyph, (58, 49), interpolation=cv2.INTER_AREA).astype(np.int16)
        blue, green, red = np.moveaxis(sample, -1, 0)
        foreground = (blue > 105) & (green > 140) & (red > 145) & (red - blue < 86)
        seen = cv2.resize(foreground.astype(np.float32), (20, 17), interpolation=cv2.INTER_AREA) > .55
        if np.count_nonzero(seen & FORT_MOVE_GLYPH) / np.count_nonzero(seen | FORT_MOVE_GLYPH) >= .78:
            return True
        # The native arrow dims and moves vertically within the fixed gold control.
        # A displaced match must still match the exact shape more closely than the centered cue.
        template = FORT_MOVE_GLYPH.astype(np.float32)
        for top, minimum in ((472, .60), (467, .72), (477, .72)):
            region = im[round(top * h / 540):round((top + 49) * h / 540),
                        round(878 * w / 960):round(936 * w / 960), 0]
            blue = cv2.resize(region, (20, 17), interpolation=cv2.INTER_AREA).astype(np.float32)
            contrast = np.median(blue[FORT_MOVE_GLYPH]) - np.median(blue[~FORT_MOVE_GLYPH])
            if contrast >= 30 and cv2.matchTemplate(blue, template, cv2.TM_CCOEFF_NORMED)[0, 0] >= minimum:
                return True
        return False

    @staticmethod
    def fort_preview_route_visible(im, marker):
        """Match a run of green march chevrons that approaches the labeled fort tile."""
        h, w = im.shape[:2]
        x, y = marker[0] * 960 - 12, marker[1] * 540 + 50
        left, top = max(0, round(x) - 310), max(0, round(y) - 210)
        right, bottom = min(960, round(x) + 310), min(540, round(y) + 210)
        area = im[round(top * h / 540):round(bottom * h / 540),
                  round(left * w / 960):round(right * w / 960)]
        sample = cv2.resize(area, (right - left, bottom - top), interpolation=cv2.INTER_AREA).astype(np.int16)
        blue, green, red = np.moveaxis(sample, -1, 0)
        marks = (green - blue > 17) & (green - red > 12) & (green > 115) & (blue > 50)
        _, _, boxes, centers = cv2.connectedComponentsWithStats(marks.astype(np.uint8))
        points, compact = [], []
        for (_, _, width, height, size), center in zip(boxes[1:], centers[1:]):
            if 6 <= width <= 16 and 3 <= height <= 8 and 18 <= size <= 65:
                points.append(center)
                compact.append(True)
            elif 7 <= width <= 13 and 9 <= height <= 14 and 24 <= size <= 80:
                points.append(center)
                compact.append(False)
        if len(points) < 4:
            return False
        points, compact = np.array(points), np.array(compact)
        target = np.array([x - left, y - top])
        for end_index in np.flatnonzero(np.linalg.norm(points - target, axis=1) <= 64):
            end = points[end_index]
            to_target = target - end
            offsets = end - points
            distances = np.linalg.norm(offsets, axis=1)
            for direction in offsets[distances >= 45] / distances[distances >= 45, None]:
                normal = np.array([-direction[1], direction[0]])
                steep = abs(direction[1]) >= .82
                if (not (steep or compact[end_index]) or to_target @ direction < -8
                        or abs(to_target @ normal) > 20):
                    continue
                aligned = offsets[(steep | compact) & (np.abs(offsets @ normal) <= 3.5)
                                  & (offsets @ direction >= 0)] @ direction
                gaps = np.diff(np.sort(aligned))
                if np.count_nonzero((gaps >= 12) & (gaps <= 22)) >= 3:
                    return True
        return False

    @staticmethod
    def centered_owned_tile(im):
        """Locate the native green tile outline after an owned-land list focus."""
        h, w = im.shape[:2]
        for left, top, right, bottom in ((419, 247, 448, 297), (512, 253, 543, 295),
                                          (450, 281, 480, 316), (486, 284, 515, 313)):
            region = im[round(top * h / 540):round(bottom * h / 540),
                        round(left * w / 960):round(right * w / 960)].astype(np.int16)
            if not region.size:
                return None
            blue, green, red = np.moveaxis(region, -1, 0)
            if np.mean((green > 175) & (green - red > 35) & (green - blue > 60)) < .12:
                return None
        return .5, .48

    @staticmethod
    def land_overview_point(label):
        match = re.fullmatch(r"\(\s*(\d{1,4})\s*,\s*(\d{1,4})\s*\)", label.strip())
        return tuple(map(int, match.groups())) if match is not None else None

    def overworld_modal(self, im):
        native_titles = {"Recall Speed+": "recall speedup", "Land Overview": "land overview",
                         "Treatment Speed+": "treatment speedup"}
        box = (590, 105, 855, 144)
        if self.overworld_modal_close(im) is not None:
            title = self.read_fixed_line(im, box)
            if title in native_titles:
                return native_titles[title]
        titles = [native_titles[label.strip()] for label, _, _ in self.read(im, *box)
                  if label.strip() in native_titles]
        return titles[0] if len(titles) == 1 else None

    def recall_offer_timer(self, im):
        if self.overworld_modal(im) != "recall speedup":
            return None
        timer = self.read_fixed_line(im, (660, 188, 800, 217), minimum_score=.93, scale=2)
        match = re.fullmatch(r"(\d{1,2}):([0-5]\d):([0-5]\d)", timer or "")
        if match is None:
            return None
        hours, minutes, seconds = map(int, match.groups())
        return hours * 3600 + minutes * 60 + seconds

    def recall_finish_option(self, im):
        """Observe Finish NOW without interpreting its label as a gem quote."""
        remaining = self.recall_offer_timer(im)
        if not remaining or self.overworld_modal_close(im) is None:
            return None
        fields = [{"text": label.strip(), "position": [round(x), round(y)]}
                  for label, x, y in self.read(im, 960, 185, 1190, 263)]
        if sum(field["text"] == "Finish NOW" for field in fields) != 1:
            return None
        return {"remaining_seconds": remaining, "finish_now_visible": True, "gem_cost": None,
                "visible_text": fields}

    def recall_owned_offer(self, im):
        """Read the first dedicated Recall Speed+ item and its own Use button."""
        remaining = self.recall_offer_timer(im)
        if remaining is None:
            return None
        titles = [label.strip() for label, _, _ in self.read(im, 347, 288, 778, 354)]
        counts = [int(label.strip()) for label, _, _ in self.read(im, 304, 365, 381, 424)
                  if re.fullmatch(r"\d{1,5}", label.strip())]
        item = re.fullmatch(r"Recall Speed\+ \(([1-9]\d*) (minute|minutes|hour|hours)\)", titles[0]) if len(titles) == 1 else None
        if item is None or len(counts) != 1:
            return None
        use = self.find_text(im, r"^Use$", (1070, 338, 1125, 384))
        item_seconds = int(item[1]) * (60 if item[2].startswith("minute") else 3600)
        return {"item": titles[0], "count": counts[0], "seconds": item_seconds,
                "remaining_seconds": remaining, "point": pt(*use) if use is not None else None}

    def recall_item_used(self, im, item):
        """Read the native notice when Use immediately closes the return offer."""
        notice = self.read_fixed_line(im, (515, 386, 945, 434), scale=2, minimum_score=.92)
        return notice == f"Used [{item}]" and self.world_map_menu_visible(im)

    @staticmethod
    def overworld_modal_close(im):
        """Match the native gold diagonal cross shared by overworld panels."""
        h, w = im.shape[:2]
        patch = im[round(66 * h / 720):round(115 * h / 720),
                   round(1192 * w / 1280):round(1242 * w / 1280)]
        if not patch.size:
            return None
        patch = cv2.resize(patch, (32, 32), interpolation=cv2.INTER_AREA).astype(np.int16)
        blue, green, red = np.moveaxis(patch, -1, 0)
        gold = (red >= 150) & (green >= 115) & (red - blue >= 45)
        y, x = np.indices(gold.shape)
        diagonals = (abs(y - x) <= 4) | (abs(y + x - 31) <= 4)
        quadrants = (gold[:16, :16], gold[:16, 16:], gold[16:, :16], gold[16:, 16:])
        if (all(np.count_nonzero(part) >= 10 for part in quadrants)
                and gold[13:19, 13:19].any()
                and np.count_nonzero(gold & diagonals) >= .7 * np.count_nonzero(gold)):
            return (1217 / 1280, 91 / 720)
        return None

    def report_badge(self, im):
        """Read a positive red notification badge. Absence stays unknown."""
        box = (1405, 489, 1436, 516)
        x0, y0, x1, y1 = box
        h, w = im.shape[:2]
        region = im[round(fy(y0) * h):round(fy(y1) * h), round(fx(x0) * w):round(fx(x1) * w)]
        if not region.size:
            return None
        blue, green, red = np.moveaxis(region.astype(np.int16), -1, 0)
        if np.mean((red >= 110) & (red - green >= 48) & (red - blue >= 40)) < .48:
            return None
        value = self.read_fixed_line(im, box, minimum_score=.85, scale=3)
        return int(value) if value and re.fullmatch(r"[1-9][0-9]?", value) else None

    def notification_visible(self, im):
        if self.fixed_screen_heading(im) == "reports":
            return True
        tokens = self._read(im, 110, 26, 365, 82, scene=self.scene_ocr is not None)
        return any(text.strip() == "Notification" for text, _, _ in tokens)

    def read_fixed_line(self, im, box, *, minimum_score=.98, scale=1):
        """Recognize a single fixed line at high confidence without text detection."""
        self.use_frame(im)
        key = "fixed_line", box, minimum_score, scale
        if key not in self.crops:
            x0, y0, x1, y1 = box
            h, w = im.shape[:2]
            region = im[round(fy(y0) * h):round(fy(y1) * h), round(fx(x0) * w):round(fx(x1) * w)]

            def recognize():
                image = (cv2.resize(region, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                         if scale != 1 else region)
                reading = self.infer(image)
                if (reading.txts and reading.scores and len(reading.txts) == len(reading.scores) == 1
                        and reading.scores[0] >= minimum_score):
                    return reading.txts[0].strip()
                return None

            self.crops[key] = self.reuse_exact_crop((key, h, w), region, recognize) if region.size else None
        if self.examined_regions is not None:
            self.record_ocr_region(im, box, "Fixed OCR", round)
        return self.crops[key]

    def shared_order_header(self, im):
        """Check the two fixed headings, with detection if their layout or text is unclear."""
        if (self.read_fixed_line(im, (139, 36, 351, 84)) == "Choose Army"
                and self.read_fixed_line(im, SWEEP_HEADING_BOX) == "Sweep"):
            return True
        tokens = self.read(im, 95, 28, 1250, 95, scene=self.scene_ocr is not None)
        army = sum(text.strip() == "Choose Army" and 95 <= x <= 450 and 28 <= y <= 88 for text, x, y in tokens)
        sweep = sum(text.strip() == "Sweep" and 600 <= x <= 1250 and 28 <= y <= 95 for text, x, y in tokens)
        return army == 1 and sweep == 1

    def army_screen(self, im):
        if self.local_page_title(im) == "Choose Army":
            return True
        if self.shared_order_ocr and self.shared_order_header(im):
            return True
        heading = " ".join(text for text, _, _ in self.read(im, 95, 28, 450, 88, scene=self.scene_ocr is not None))
        return "Choose Army" in heading or self.screen(im, fast=False) == "armies"

    def army_order_footer_visible(self, im):
        """The order panel can outlast the army list during Back."""
        return self.read_fixed_line(im, (910, 686, 1038, 719), minimum_score=.96, scale=2) == "Requires"

    def map_screen(self, im):
        if self.fixed_mobs_caption(im):
            return "search"
        panel = " ".join(t for t, _, _ in self.read(im, 310, 210, 625, 345))
        if "wandering" in panel:
            return "search"
        return "other search" if re.search(r"Starting point|resource|Search for", panel) else "map"

    def fixed_mobs_caption(self, im):
        return (self.read_fixed_line(im, (398, 222, 524, 253), scale=2) == "Search for"
                and self.read_fixed_line(im, (392, 249, 613, 289), scale=2) == "wandering troops")

    def mobs_caption_visible(self, im):
        if self.fixed_mobs_caption(im):
            return True
        caption = " ".join(t.strip() for t, _, _ in self.read(im, 310, 210, 625, 345))
        return re.search(r"\bSearch for wandering troops\b", caption, re.I) is not None

    def mobs_chooser_visible(self, im):
        return self.read_fixed_line(im, (173, 115, 255, 150), scale=2) == "Mobs"

    def mob_search_panel_ready(self, im):
        if not self.mobs_caption_visible(im):
            return False
        level, origin, _, _ = self.panel(im)
        return level is not None and origin is not None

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

    @staticmethod
    def search_slider_at_ceiling(im):
        """Read the gold slider thumb at the right stop without pressing Plus."""
        h, w = im.shape[:2]
        control = im[round(fy(405) * h):round(fy(464) * h), round(fx(358) * w):round(fx(580) * w)]
        if not control.size:
            return False
        sample = cv2.resize(control, (222, 59), interpolation=cv2.INTER_LINEAR)
        mask = cv2.inRange(cv2.cvtColor(sample, cv2.COLOR_BGR2HSV), (13, 85, 235), (37, 255, 255))
        _, _, boxes, centers = cv2.connectedComponentsWithStats(mask)
        thumbs = [(x, y) for (_, _, width, height, size), (x, y) in zip(boxes[1:], centers[1:])
                  if 11 <= width <= 26 and 27 <= height <= 51 and 240 <= size <= 820]
        return len(thumbs) == 1 and 208 <= thumbs[0][0] <= 218 and 22 <= thumbs[0][1] <= 37

    @staticmethod
    def search_focus_ready(im):
        """Recognize the centered gold search marker before opening the world-map tile."""
        h, w = im.shape[:2]
        area = im[round(fy(286) * h):round(fy(386) * h), round(fx(981) * w):round(fx(1063) * w)]
        if not area.size:
            return False
        sample = cv2.resize(area, (82, 100), interpolation=cv2.INTER_AREA)
        mask = cv2.inRange(cv2.cvtColor(sample, cv2.COLOR_BGR2HSV), (12, 90, 244), (38, 255, 255))
        _, _, boxes, centers = cv2.connectedComponentsWithStats(mask)
        markers = [(x, y) for (_, _, width, height, size), (x, y) in zip(boxes[1:], centers[1:])
                   if 14 <= width <= 49 and 18 <= height <= 56 and 90 <= size <= 950
                   and 24 <= x <= 58 and 22 <= y <= 64]
        return len(markers) == 1

    @staticmethod
    def visible_route_at(im, point):
        """Find a row of small, evenly spaced route glyphs ending at the map tile."""
        h, w = im.shape[:2]
        x, y = point
        x0, x1 = round((x - 180 / 1280) * w), round((x + 180 / 1280) * w)
        y0, y1 = round((y - 150 / 720) * h), round((y + 150 / 720) * h)
        if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
            return False
        area = cv2.resize(im[y0:y1, x0:x1], (360, 300), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(area, cv2.COLOR_BGR2HSV)
        center = np.array([180, 150])
        for low, high in ((0, 20), (17, 43), (39, 64), (53, 94), (87, 122), (115, 154), (145, 179)):
            mask = cv2.inRange(hsv, (low, 67, 145), (high, 255, 255))
            _, _, boxes, centers = cv2.connectedComponentsWithStats(mask)
            glyphs = np.array([position - center for (_, _, width, height, size), position
                               in zip(boxes[1:], centers[1:])
                               if 4 <= width <= 22 and 2 <= height <= 14 and 11 <= size <= 115])
            if len(glyphs) >= 4 and Reader.route_ends_at_tile(glyphs):
                return True
        return False

    @staticmethod
    def route_ends_at_tile(glyphs):
        """Check spacing and the endpoint together, rejecting a line across the tile."""
        radii = np.linalg.norm(glyphs, axis=1)
        for first in glyphs[(radii >= 5) & (radii <= 54)]:
            nearby = glyphs - first
            gaps = np.linalg.norm(nearby, axis=1)
            for offset in nearby[(gaps >= 13) & (gaps <= 38)]:
                spacing = np.linalg.norm(offset)
                direction = offset / spacing
                perpendicular = np.array([-direction[1], direction[0]])
                start = first @ direction
                if start < 0 or abs(first @ perpendicular) > 11:
                    continue
                along = nearby @ direction
                across = np.abs(nearby @ perpendicular)
                aligned = along[across < 3.2]
                # A target pin can obscure several glyphs and the two visible sides can curve.
                continuing = np.sort(along[(along < -start - 12) & (across < 9.5)])
                if np.any((np.diff(continuing) >= spacing * .6) & (np.diff(continuing) <= spacing * 1.4)):
                    continue
                if not all(np.any(np.abs(aligned - step * spacing) <= max(4, step * 2))
                           for step in (2, 3)):
                    continue
                return True
        return False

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

    def shifted_mob_coordinates(self, im):
        """Read the left-shifted mob details next to an open march panel."""
        tokens = self.read(im, 69, 132, 384, 699)
        army_rows = [text for text, _, y in tokens if 360 <= y <= 435
                     and re.fullmatch(r"Number of armies\s+\d+/\d+", text.strip(), re.IGNORECASE)]
        if len(army_rows) != 1 or not any(355 <= y <= 420 and re.search(r"\bLv\.?\s+\d+\b", text)
                                        for text, _, y in tokens):
            return None
        points = [tuple(map(int, match.groups())) for text, _, y in tokens if 620 <= y <= 685
                  and (match := re.fullmatch(r"\((\d{1,4})\s*,\s*(\d{1,4})\)", text.strip()))]
        return points[0] if len(points) == 1 else None

    def map_selection(self, im):
        """Identify the selected map object from its labelled actions and detail card."""
        actions = {text.strip() for text, _, _ in self.read(im, 815, 315, 1330, 519)}
        if actions & {"Enter", "Summon", "March"}:
            detail = self.read(im, 230, 150, 645, 697)
            coordinates = [tuple(map(int, match.groups())) for text, _, _ in detail
                           if (match := re.fullmatch(r"\s*\((\d{1,4})\s*[,.:]\s*(\d{1,4})\)\s*", text))]
            if len(coordinates) == 1 and "Enter" in actions and "Summon" in actions and "March" not in actions:
                return "settlement", coordinates[0]
            if (len(coordinates) == 1 and "March" in actions and not actions & {"Enter", "Summon"}
                    and any(re.fullmatch(r"(?:\d+\s+)?Power Land", text.strip()) for text, _, _ in detail)):
                return "land", coordinates[0]
            return "unresolved", None
        if "Sweep" in actions:
            candidate = self.card(im)
            return ("mob", candidate[1]) if candidate is not None else ("unresolved", None)
        return "neutral", None

    def centered_settlement_owner(self, im, owner):
        """Match the exact settlement label over the center of the world map."""
        return self.centered_settlement_label(im, owner) is not None

    def centered_land_details(self, im):
        """Identify the map's centered Power Land card and its close affordance."""
        tokens = self.read(im, 520, 310, 915, 740)
        if not any(re.fullmatch(r"(?:\d+\s+)?Power Land", text.strip()) for text, _, _ in tokens):
            # The Move action appears before the selected land card has finished opening.
            move = self.find_text(im, r"^Move$", (1235, 505, 1438, 648))
            return (None, None) if move else None
        points = [(x, y) for text, x, y in tokens if text.strip() in {"X", "×"}
                  and 785 <= x <= 900 and 345 <= y <= 435]
        coordinates = [tuple(map(int, match.groups())) for text, _, y in tokens if 625 <= y <= 735
                       and (match := re.fullmatch(r"\((\d{1,4})\s*,\s*(\d{1,4})\)", text.strip()))]
        return (coordinates[0] if len(coordinates) == 1 else None,
                points[0] if len(points) == 1 else None)

    def compact_land_selection(self, im):
        """Recognize the visible Move control without an expanded Power Land card."""
        tokens = self.read(im, 520, 310, 915, 740)
        return (not any(re.fullmatch(r"(?:\d+\s+)?Power Land", text.strip()) for text, _, _ in tokens)
                and self.find_text(im, r"^Move$", (1235, 505, 1438, 648)) is not None)

    def centered_settlement_label(self, im, owner):
        labels = self.read(im, 620, 154, 1000, 230)
        expected = owner.strip().casefold()
        points = [(x, y) for text, x, y in labels if expected and text.strip().casefold() == expected]
        return points[0] if len(points) == 1 else None

    def find_text(self, im, pattern, box=(18, 23, 1438, 819)):
        """Position of the first text matching the pattern, or None."""
        for t, x, y in self.read(im, *box):
            if re.search(pattern, t.strip()):
                return x, y
        return None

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
        txt, rows = self.read(im, 45, 91, 442, ARMY_READER_BOTTOM), []
        for t, x, y in txt:
            lead = re.match(r"^\s*(\d{1,2})\s*(?=[^\W\d_])", t)
            name = (t[lead.end():] if lead else t).strip()
            if x < 330 and len(re.findall(r"[^\W\d_]", name)) >= 3 and "ettlement" not in t and "army" not in t:
                if re.fullmatch(r"[IlⅠⅡⅢⅣⅤV1|]+", name):
                    continue                 # unit tier badge, not a commander
                row = {"name": self.commander_label(name), "y": y, "level": int(lead.group(1)) if lead else None,
                       "stamina": None, "power": None}
                for u, ux, uy in txt:
                    dy, v = uy - y, self.num(u)
                    if v is None:
                        continue
                    if 350 < ux < 430 and 20 < dy < 52:
                        if v <= 999:
                            # The lightning bolt can be recognized as a leading digit.
                            row["stamina"] = v if v <= 200 else v % 100
                        elif re.fullmatch(r"4(?:1[0-9]{2}|200)", u.strip()):
                            expected = v - 4000
                            if self.read_stamina_digits(im, y) == expected:
                                row["stamina"] = expected
                    elif 190 < ux < 320 and 20 < dy < 52:
                        row["power"] = v
                    elif ux < 100 and -8 < dy < 25 and v <= 99:
                        row["level"] = v
                counts = self.army_troop_counts(im, txt, y)
                row["troop_count"] = sum(counts) if counts is not None else None
                rows.append(row)
        return rows

    def army_troop_counts(self, im, tokens, name_y):
        if name_y + TROOP_COUNT_MAX_OFFSET > ARMY_READER_BOTTOM:
            return None
        candidates = sorted((x, y, text.strip()) for text, x, y in tokens
                            if 230 <= x <= 420 and 119 <= y - name_y <= TROOP_COUNT_MAX_OFFSET
                            and re.search(r"[0-9]", text))
        if (not candidates or len(candidates) > 3
                or any(right[0] - left[0] < 40 for left, right in zip(candidates, candidates[1:]))):
            return None

        counts = []
        for x, y, token in candidates:
            if re.fullmatch(ARMY_TROOP_NUMBER, token):
                counts.append(int(token.replace(",", "").replace(".", "")))
                continue
            # Broad OCR can join all three formations or attach the count's shield icon.
            # Only recover a value when independent crops of this row agree with the broad text.
            if (len(candidates) == 1 and 280 <= x <= 348
                    and re.fullmatch(rf"(?:{ARMY_GROUPED_TROOP_NUMBER}){{3}}", token)):
                expected = tuple(int(number.replace(",", "").replace(".", ""))
                                 for number in re.findall(ARMY_GROUPED_TROOP_NUMBER, token))
                observed = tuple(self.read_army_troop_number(im, left, right, round(y), minimum_score=.90)
                                 for left, right in ARMY_THREE_TROOP_SLOTS)
                return observed if observed == expected else None
            prefixed = re.fullmatch(rf"[iIl|]({ARMY_GROUPED_TROOP_NUMBER})", token)
            if not prefixed:
                return None
            expected = int(prefixed[1].replace(",", "").replace(".", ""))
            left = round(x) - 1
            observed = self.read_army_troop_number(im, left, min(left + 64, 436), round(y))
            if observed != expected:
                return None
            counts.append(observed)
        return tuple(counts)

    def read_army_troop_number(self, im, left, right, y, *, minimum_score=.95):
        label = self.read_fixed_line(im, (left, y - 12, right, y + 13), minimum_score=minimum_score, scale=3)
        if label and re.fullmatch(ARMY_TROOP_NUMBER, label):
            return int(label.replace(",", "").replace(".", ""))
        return None

    def read_stamina_digits(self, im, y):
        """Read the digits alone, after the lightning icon, in the same captured card."""
        digits = self.read_fixed_line(im, (376, y + 22, 427, y + 48), minimum_score=.95, scale=4)
        return int(digits) if digits and re.fullmatch(r"[0-9]{3}", digits) else None

    def order(self, im):
        """After picking an army: (can send, march seconds, stamina cost)."""
        txt = [(t, x, y) for t, x, y in self.order_text(im) if y >= 500]
        joined = " ".join(t for t, _, _ in txt)
        secs = cost = None
        for t, x, y in txt:
            m = re.search(r"(\d\d):(\d\d):(\d\d)", t)
            if m and y > 755:
                secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            m = re.match(r"^\D*(\d{1,3})\s*/\s*\d{1,3}$", t)
            if m and x > 920 and 715 < y < 760:
                cost = int(m.group(1))
        return bool(self.order_button_is_gold(im) and secs is not None and "outside" not in joined), secs, cost

    @staticmethod
    def order_button_is_gold(im):
        h, w = im.shape[:2]
        b = im[int(fy(700) * h):int(fy(725) * h), int(fx(1310) * w):int(fx(1405) * w)].reshape(-1, 3).mean(0)
        return b[2] > b[0] + 30          # gold = send, blue = target out of range

    def fast_sweep_location(self, im):
        if im.shape[1] < 1920:
            return None
        text = self.read_fixed_line(im, (880, 328, 1020, 360))
        match = re.fullmatch(r"\(([0-9]{1,4}),\s*([0-9]{1,4})\)", text or "")
        return tuple(map(int, match.groups())) if match else None

    def fast_order_preview(self, im):
        """Read a known preview layout. Input still requires the full quote checks."""
        coordinates = self.fast_sweep_location(im)
        if (coordinates is None or not self.shared_order_header(im) or not self.order_button_is_gold(im)
                or self.read_fixed_line(im, (910, 686, 1038, 719)) != "Requires"):
            return None
        level = self.combat_level_label(self.read_fixed_line(im, (758, 698, 883, 742)) or "")
        power = self.read_fixed_line(im, (621, 697, 730, 744)) or ""
        stamina = self.read_fixed_line(im, (947, 727, 1054, 760)) or ""
        travel = self.read_fixed_line(im, (944, 765, 1064, 800)) or ""
        if level is None or not re.fullmatch(r"[1-9][0-9]*(?:,[0-9]{3})*", power):
            return None
        cost = re.fullmatch(r"([0-9]{1,3})/([0-9]{1,3})", stamina)
        timer = re.fullmatch(r"([0-9]{2}):([0-5][0-9]):([0-5][0-9])", travel)
        if not cost or not timer or not 0 < int(cost[1]) <= int(cost[2]):
            return None
        hours, minutes, seconds = map(int, timer.groups())
        return {"target": (level, list(coordinates)), "cost": int(cost[1]), "stamina": int(cost[2]),
                "seconds": hours * 3600 + minutes * 60 + seconds,
                "power": int(power.replace(",", "")), "difficulty": self.faded_order_banner(im)}

    def sweep_target(self, im):
        """The army screen labels the map unit and combat level in separate regions."""
        shared_header = self.shared_order_ocr and self.shared_order_header(im)
        if not shared_header and (not self.army_screen(im) or not self.find_text(im, r"^Sweep$", (600, 23, 1250, 95))):
            return None
        coordinates = self.sweep_location(im)
        levels = []
        for token, x, y in self.order_text(im):
            if not 690 <= y <= 738:
                continue
            label = token.strip() if 560 <= x <= 930 and token.strip().startswith("Lv") else None
            if label is None and 504 <= x <= 743:
                power = self.defender_power_label(token)
                if power is not None:
                    label = power[1]
            if label is not None:
                level = self.combat_level_label(label)
                if level is None:
                    return None
                levels.append(level)
        if coordinates is not None and len(levels) == 1:
            return levels[0], list(coordinates)
        return None

    @staticmethod
    def combat_level_label(text):
        number = r"[1-9][0-9]?"
        prefix = r"Lv\.?\s*"
        text = text.strip()
        bare = re.fullmatch(prefix + f"({number})", text)
        if bare:
            return int(bare[1])
        spaced = re.fullmatch(prefix + rf"({number})\s+({number})\s*/\s*({number})", text)
        if spaced:
            return int(spaced[1]) if int(spaced[2]) <= int(spaced[3]) else None
        joined = re.fullmatch(prefix + rf"([0-9]{{2,4}})\s*/\s*({number})", text)
        if not joined:
            return None
        # The OCR can remove the space before the army count, e.g. "Lv.401/1".
        digits, capacity = joined[1], int(joined[2])
        splits = [(digits[:end], digits[end:]) for end in (1, 2)]
        levels = [int(level) for level, count in splits
                  if re.fullmatch(number, level) and re.fullmatch(number, count) and int(count) <= capacity]
        return levels[0] if len(levels) == 1 else None

    @staticmethod
    def defender_power_label(text):
        # OCR can render the crossed weapons beside defender power as X, × or ¥.
        match = re.fullmatch(r"[Xx×¥￥]?\s*(\d+(?:,\d{3})*)(?:\s+(Lv\..+))?", text.strip())
        if match:
            return int(match[1].replace(",", "")), match[2]

    def sweep_location(self, im):
        coordinates = self.sweep_locations(im)
        return coordinates[0] if len(coordinates) == 1 else None

    def sweep_locations(self, im):
        location = " ".join(t for t, _, _ in self.read(im, 760, 250, 1200, 392))
        return [tuple(map(int, match)) for match in re.findall(r"\((\d{1,4})\s*[,.:]\s*(\d{1,4})\)", location)]

    def order_text(self, im):
        top = 473 if self.shared_order_ocr else 500
        return self.read(im, 470, top, 1438, 805)

    def order_low_units(self, im):
        """Recognize the native troop warning in the current Sweep footer."""
        return any(text.strip().casefold() == "unit numbers are low" and 1115 <= x <= 1415 and 649 <= y <= 681
                   for text, x, y in self.order_text(im))

    def order_banner_tokens(self, im):
        box = (690, 473, 1185, 542)
        if not (self.shared_order_ocr and isinstance(im, np.ndarray) and self.scene_ocr is not None):
            return self.read(im, *box)
        # Keep the detector's padded context and exact token bounds. Only the
        # redundant tight detector pass uses the small-scene engine.
        x0, y0, x1, y1 = box
        padded = self._read(im, x0, y0 - 50.5, x1, y1 + 50.5)
        in_banner = [token for token in padded if x0 <= token[1] <= x1 and y0 <= token[2] <= y1]
        return in_banner or self._read(im, *box, scene=True)

    def encounter_difficulty(self, im):
        label, _ = self.difficulty_evidence(im)
        return label

    def difficulty_evidence(self, im):
        """Keep contradictory or unsupported labels distinct from missing text."""
        broad = None
        if self.shared_order_ocr:
            broad, conflict = self.classify_order_banner(self.order_text(im))
            if conflict:
                return None, True
        narrow, conflict = self.classify_order_banner(self.order_banner_tokens(im))
        if conflict or (broad is not None and narrow not in (None, broad)):
            return None, True
        if broad is not None or narrow is not None:
            return broad or narrow, False
        return (self.faded_order_banner(im) if isinstance(im, np.ndarray) else None), False

    def order_banner(self, im):
        """Read only the transient difficulty banner on the supplied frame."""
        label, conflict = self.classify_order_banner(self.order_banner_tokens(im))
        if label is not None or conflict:
            return label
        return self.faded_order_banner(im) if isinstance(im, np.ndarray) else None

    @staticmethod
    def classify_order_banner(tokens):
        # The mob's countdown sits above the difficulty label in the same OCR crop.
        words = sorted(((normalized(text), x, y) for text, x, y in tokens
                        if 690 <= x <= 1185 and 473 <= y <= 542
                        and not (y < 492 and re.search(r"mob\S*sapp|disapp|[0-9]{2}:[0-9]{2}:[0-9]{2}", text, re.I))),
                       key=lambda token: token[1])
        if not words:
            return None, False
        if len(words) == 1:
            label, _, y = words[0]
            if 508 <= y <= 542:
                if label in VERIFIED_DIFFICULTIES:
                    return label, False
                if (label in {"evenly", "matched"}
                        or (1 <= len(label) <= 3 and label not in {"no", "not", "too"})):
                    return None, False
        if len(words) == 2:
            (left, x1, y1), (right, x2, y2) = words
            if 508 <= min(y1, y2) and 110 <= x2 - x1 <= 185 and abs(y2 - y1) <= 8:
                label = f"{left} {right}"
                if label in VERIFIED_DIFFICULTIES:
                    return label, False
        return None, True

    def faded_order_banner(self, im):
        """Recover exact text lost to the banner's transparency over the map."""
        self.use_frame(im)
        key = ("faded order banner",)
        if key in self.crops:
            return self.crops[key]
        height, width = im.shape[:2]
        if width < 1920 or height < 1080:
            self.crops[key] = None
            return None
        x0, y0, x1, y1 = 786, 516, 1120, 558
        crop = im[int(fy(y0) * height):int(fy(y1) * height), int(fx(x0) * width):int(fx(x1) * width)]
        size = round((x1 - x0) * 1.33), round((y1 - y0) * 1.33)
        gray = cv2.cvtColor(cv2.resize(crop, size, interpolation=cv2.INTER_CUBIC), cv2.COLOR_BGR2GRAY)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
        letters = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, kernel)
        contrast = cv2.normalize(letters, None, 0, 255, cv2.NORM_MINMAX)
        padded = cv2.copyMakeBorder(contrast, 6, 6, 6, 6, cv2.BORDER_REPLICATE)
        result = self.infer(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
        label = None
        if result.txts and len(result.txts) == 1 and result.scores[0] >= .84:
            recognized = normalized(result.txts[0])
            if recognized in VERIFIED_DIFFICULTIES:
                label = recognized
        self.crops[key] = label
        return label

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

    def apothecary_capacity(self, im):
        """Read the gauge after the Apothecary title has been identified."""
        gauge = self.read_fixed_line(im, (202, 146, 341, 193), minimum_score=.88, scale=3)
        if gauge:
            capacity = self.panel_capacity([(gauge, 0, 0)], decimal=True)
            if capacity is not None:
                return capacity
        return self.panel_capacity(self.read(im, 135, 125, 395, 205), decimal=True)

    def read_queue_counter(self, im, box):
        # Direct recognition excludes the adjacent hourglass, which full-line OCR can read as an 8.
        h, w = im.shape[:2]
        x0, y0, x1, y1 = box
        crop = im[int(fy(y0) * h):int(fy(y1) * h), int(fx(x0) * w):int(fx(x1) * w)]
        if crop.size == 0:
            return None
        enlarged = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        padded = cv2.copyMakeBorder(enlarged, 6, 6, 6, 6, cv2.BORDER_REPLICATE)
        recognized = self.infer(padded)
        return self.panel_capacity([(token, 0, 0) for token in recognized.txts or ()], limit=20)

    @staticmethod
    def display_seconds(text):
        stamp = re.fullmatch(r"([0-9]{2,}):([0-5][0-9]):([0-5][0-9])", text.strip())
        if stamp is None:
            return None
        hours, minutes, seconds = map(int, stamp.groups())
        return hours * 3600 + minutes * 60 + seconds

    def active_treatment(self, im):
        """Read aggregate treated units and a countdown from the same footer row."""
        return self.active_treatment_tokens(self.read(im, 600, 602, 1320, 684))

    def active_treatment_tokens(self, tokens):
        units, timers = [], []
        number = r"[0-9]+(?:,[0-9]{3})*"
        amount = rf"({number})\s*[/|]\s*({number})"
        for text, x, y in tokens:
            if 640 <= x <= 1000 and 626 <= y <= 655:
                match = re.fullmatch(rf"In treatment\s*{amount}", text.strip())
                if match is None and any(label.strip() == "In treatment" and 640 <= lx < x
                                         and abs(ly - y) <= 6 for label, lx, ly in tokens):
                    # The separate unit icon can be read as t before the number.
                    match = re.fullmatch(rf"t?{amount}", text.strip())
                if match:
                    done, count = (int(amount.replace(",", "")) for amount in match.groups())
                    if 0 <= done <= count and count > 0:
                        units.append((done, count, y))
            elif 1110 <= x <= 1275 and 626 <= y <= 655:
                if (seconds := self.display_seconds(text)) is not None:
                    timers.append((seconds, y))
        if len(units) != 1 or len(timers) != 1 or abs(units[0][2] - timers[0][1]) > 8:
            return None
        done, count, _ = units[0]
        return {"displayed_numerator": done, "units": count, "remaining_seconds": timers[0][0]}

    def treatment_speed_inventory(self, im):
        """Observe only exact owned-item labels, their amount and the active timer."""
        tokens = self.read(im, 218, 73, 1210, 677)
        title = [text for text, x, y in tokens if 595 <= x <= 855 and 95 <= y <= 144
                 and text.strip() == "Treatment Speed+"]
        timers = [seconds for text, x, y in tokens if 600 <= x <= 850 and 193 <= y <= 228
                  and (seconds := self.display_seconds(text)) is not None]
        if len(title) != 1 or len(timers) != 1:
            return None
        items = {}
        known = {"Universal Speed+ (5 minutes)": 300, "Treatment Speed+ (30 minutes)": 1800,
                 "Treatment Speed+ (3 hours)": 10800}
        for label, seconds in known.items():
            rows = [y for text, x, y in tokens if 405 <= x <= 830 and 298 <= y <= 606
                    and text.strip() == label]
            if len(rows) != 1:
                continue
            y = rows[0]
            counts = [int(text.strip()) for text, x, ty in tokens if 300 <= x <= 389 and 62 <= ty - y <= 77
                      and re.fullmatch(r"[0-9]{1,6}", text.strip())]
            buttons = [text for text, x, ty in tokens if 1030 <= x <= 1160 and 24 <= ty - y <= 40
                       and text.strip() == "Use"]
            if len(counts) == len(buttons) == 1:
                items[label] = {"seconds": seconds, "owned": counts[0]}
        return {"panel": "treatment_speed", "remaining_seconds": timers[0], "visible_items": items}

    def maintenance_status(self, im):
        """Read display-level gauges. Aggregate queue counts do not qualify an enqueue."""
        title = self.find_text(im, r"^Apothecary$", (115, 23, 550, 102))
        if self.find_text(im, r"^Treatment Speed\+$", (555, 81, 922, 170)):
            return self.treatment_speed_inventory(im)
        if title or self.apothecary_title_line(im):
            occupancy = self.apothecary_capacity(im)
            footer = self.treatment_footer(im)
            draft = footer["draft"]
            if draft is not None:
                draft["visible_rows"] = self.treatment_rows(im)
                draft["complete_selection"] = False
            empty = bool(self.find_text(im, r"^No wounded soldiers in need of treatment$", (700, 381, 1315, 474)))
            return {"panel": "apothecary", "occupancy": occupancy,
                    "percent": round(occupancy["used"] * 100 / occupancy["capacity"], 2) if occupancy else None,
                    "draft": draft, "active_treatment": footer["active"],
                    "no_wounded_displayed": True if empty else None}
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
        if self.find_text(im, r"^Reinforce$", (115, 23, 550, 102)):
            # Retain the native menu layout for qualification. A title alone cannot bind an army or a draft.
            return {"panel": "fort_reinforce", "draft_verified": False,
                    "visible_fields": [{"text": text, "position": [round(x), round(y)]}
                                       for text, x, y in self.read(im, 95, 100, 1395, 814)]}
        outfit = self.outfit_reserve_status(im)
        if outfit is not None:
            return {**outfit, "draft_allocation": None, "outfit_field_text": self.outfit_field_evidence(im)}
        if self.find_text(im, r"^Army$", (115, 23, 550, 102)):
            return self.army_refill_notice(im)
        if (self.find_text(im, r"^Gold Levy$", (270, 454, 770, 548))
                and (self.find_text(im, r"^Main Hall$", (600, 168, 900, 263))
                     or {"Build", "Barracks"} <= {text.strip() for text, _, _ in self.read(im, 25, 760, 380, 819)})):
            return {"panel": "settlement", "gold_levy_control_visible": True, "levy_quote": None}
        if offer := self.recall_finish_option(im):
            return {"panel": "recall_speedup", **offer}
        march = self.focused_march_route(im)
        if march:
            current = next(iter(self.observed_sweeping_marches(im)), {})
            return {"panel": "march_route", **march, "remaining_seconds": current.get("remaining_seconds")}
        auto = self.army_auto_confirmation(im)
        if auto is not None:
            return auto
        commander = self.outfit_commander(im)
        if commander:
            return {"panel": "unclassified_named_army_view", "commander": commander, "draft_allocation": None,
                    "outfit_field_text": self.outfit_field_evidence(im)}
        return None

    def conscript_status(self, im, *, slider_anchor=None):
        """Read an idle-slot grid as screen positions. Active jobs and draft rows need separate proof."""
        tokens = self.read(im, 43, 625, 495, 774)
        if not any(t.strip() == "Queue" and 635 <= y <= 655 for t, _, y in tokens):
            return None
        positions = {"upper_left": (174, 691), "upper_right": (393, 691),
                     "lower_left": (174, 748), "lower_right": (393, 748)}
        idle, running = {}, {}
        for position, (center_x, center_y) in positions.items():
            labels = [text.strip() for text, x, y in tokens if abs(x - center_x) <= 28 and abs(y - center_y) <= 16]
            idle[position] = "idle" if labels == ["Idle"] else None
            row = [text.strip() for text, x, y in tokens if center_x - 62 <= x <= center_x + 55
                   and abs(y - center_y) <= 18]
            progress_label = row.count("Conscripting")
            times = [value for text in row if (value := self.display_seconds(text)) is not None]
            if progress_label == 1 and len(times) == 1 and "Idle" not in row and not any(
                    re.fullmatch(r"\+[0-9,]+", label) for label in row):
                running[position] = {"remaining_seconds": times[0]}
        prompt = "Drag any unit to conscript it"
        idle_grid = all(label == "idle" for label in idle.values())
        empty = (idle_grid and isinstance(im, np.ndarray)
                 and self.read_fixed_line(im, (522, 701, 887, 741), minimum_score=.94) == prompt)
        if not empty:
            empty = self.find_text(im, f"^{prompt}$", (515, 678, 940, 754)) is not None
        draft = None if empty else self.conscript_draft(im, tokens, positions, slider_anchor)
        return {"panel": "conscript", "visible_slots": idle, "running_slots": running,
                "empty_draft": True if empty else None, "draft": draft}

    def conscript_draft(self, im, queue, positions, slider_anchor=None):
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
            if "Idle" in row or "Conscripting" in row:
                continue
            details = batch(row)
            if (details is None and isinstance(im, np.ndarray) and not any(label.startswith("+") for label in row)
                    and any(self.display_seconds(label) is not None for label in row)):
                for box in ((center_x - 61, center_y - 26, center_x + 37, center_y - 2),
                            (center_x - 62, center_y - 25, center_x + 31, center_y)):
                    quantity_label = self.read_fixed_line(im, box, minimum_score=.85, scale=2)
                    if quantity_label and (details := batch([*row, quantity_label])) is not None:
                        break
            if details is not None:
                drafts.append((position, details))
        if len(drafts) != 1:
            return None
        position, (quantity, seconds) = drafts[0]
        if not seconds:
            return None
        slider_tokens = self.read(im, 85, 110, 1395, 493)
        matching_sliders = []
        quantity_labels = (f"+{quantity}", f"+{quantity:,}")
        if slider_anchor is not None:
            quantity_labels += (str(quantity), f"{quantity:,}")
        prefix = r"\+?" if slider_anchor is not None else r"\+"
        for token, x, y in slider_tokens:
            label = token.strip()
            joined = re.fullmatch(rf"({prefix}[1-9]\d*(?:,\d{{3}})*)\s*(\d{{2}}:[0-5]\d:[0-5]\d)", label)
            if joined:
                labels = ["+" + joined[1].lstrip("+"), joined[2]]
            elif label in quantity_labels:
                labels = ["+" + label.lstrip("+"), *(text.strip() for text, tx, ty in slider_tokens
                          if x < tx <= x + 140 and abs(y - ty) <= 8)]
            else:
                continue
            if batch(labels) == (quantity, seconds):
                matching_sliders.append((x, y))
        if len(matching_sliders) != 1:
            return None
        x, y = matching_sliders[0]
        if slider_anchor is not None and not (abs(x - slider_anchor[0]) <= 100 and 75 <= slider_anchor[1] - y <= 145):
            return None
        return {"position": position, "quantity": quantity, "duration_seconds": seconds}

    def outfit_commander(self, im, *, expected=None):
        level_and_name = r"[1-9]\d?\s+([^\W\d_][^\d]+)"
        if expected is not None and isinstance(im, np.ndarray):
            heading = self.read_fixed_line(im, (1010, 24, 1375, 66), minimum_score=.94)
            if match := re.fullmatch(level_and_name, heading or ""):
                commander = self.commander_label(match[1])
                if normalized(commander) == normalized(expected):
                    return commander
        tokens = self.read(im, 1000, 12, 1455, 70)
        merged = [match[1] for token, _, _ in tokens
                  if (match := re.fullmatch(level_and_name, token.strip()))]
        split = [text.strip() for text, x, y in tokens if 1055 <= x < 1415
                 and re.fullmatch(r"[^\W\d_][^\d]+", text.strip())
                 and sum(1010 <= lx <= 1055 and abs(ly - y) <= 7
                         and re.fullmatch(r"[1-9]\d?", level.strip()) is not None
                         for level, lx, ly in tokens) == 1]
        names = {self.commander_label(name) for name in [*merged, *split]}
        return names.pop() if len(names) == 1 else None

    def army_refill_notice(self, im):
        commander = self.outfit_commander(im)
        command = self.army_command_gauge(im)
        if commander is None or command is None or command["used"] != command["capacity"]:
            return None
        tokens = self.read(im, 530, 380, 950, 453)
        found = []
        for token, x, y in tokens:
            match = re.fullmatch(r"([^\W\d_][^\d]+) gained(?: (\d+(?:,\d{3})*))?", token.strip())
            if match is None:
                continue
            counts = [match[2]] if match[2] else [text.strip() for text, tx, ty in tokens if 30 <= tx - x <= 145
                                                   and abs(ty - y) <= 6 and re.fullmatch(r"\d+(?:,\d{3})*", text.strip())]
            if len(counts) == 1 and (count := int(counts[0].replace(",", ""))) > 0:
                found.append((match[1], count))
        if len(found) != 1:
            return None
        troop, count = found[0]
        formations = [int(text.strip().replace(",", "")) for text, x, y in self.read(im, 640, 180, 1370, 378)
                      if 680 <= x <= 1335 and 210 <= y <= 365
                      and re.fullmatch(r"[1-9]\d*(?:,\d{3})*", text.strip())]
        return {"panel": "army_refill_notice", "commander": commander, "command": command,
                "troop_gained": {troop: count}, "visible_formation_counts": formations, "reserve_delta_verified": False}

    def army_command_gauge(self, im):
        if isinstance(im, np.ndarray):
            fixed = self.read_fixed_line(im, (1040, 131, 1135, 160), minimum_score=.94, scale=2)
            if fixed and (gauge := self.panel_capacity([(fixed.replace("|", "/"), 0, 0)])) is not None:
                return gauge
        box = (1000, 120, 1150, 173)
        tokens = self.read(im, *box)
        gauge = self.panel_capacity([(token.replace("|", "/") if re.fullmatch(r"\d+\|\d+", token) else token, x, y)
                                     for token, x, y in tokens])
        if (gauge is None and isinstance(im, np.ndarray) and im.shape[1] > 1280
                and len(tokens) == 1 and re.fullmatch(r"\d{2,}", tokens[0][0])):
            # Recover a separator merged into the digits at the normal capture scale.
            gauge = self.panel_capacity(self.read(recognition_frame(im, 1280), *box))
        return gauge

    def army_auto_confirmation(self, im, *, controls=False):
        """Recognize the native fill prompt, which shows no exact named allocation."""
        tokens = [(text.strip(), x, y) for text, x, y in self.read(im, 420, 185, 1040, 600)]

        def anchored(label, left, right, top, bottom):
            return sum(text == label and left <= x <= right and top <= y <= bottom for text, x, y in tokens) == 1

        if (anchored("Auto", 640, 820, 209, 267) and anchored("Cancel", 510, 670, 545, 597)
                and anchored("OK", 800, 931, 545, 597)):
            body = " ".join(text for text, _, y in sorted(tokens, key=lambda token: token[2]) if 350 <= y <= 450)
            if "will fill this Army to its max allowable Command." in body:
                if controls:
                    return {label: (x, y) for text, x, y in tokens for label, left, right in (
                        ("Cancel", 510, 670), ("OK", 800, 931))
                            if text == label and left <= x <= right and 545 <= y <= 597}
                return {"panel": "army_auto_confirmation", "draft_allocation": None}
        return None

    def army_refill_control(self, im):
        """Locate the smaller native Auto button above the labeled Outfit control."""
        outfit = self.find_text(im, r"^Outfit$", (1300, 728, 1534, 840))
        if outfit is None:
            return None
        x, y = outfit[0], outfit[1] - 180
        h, w = im.shape[:2]
        icon = im[round(fy(y - 26) * h):round(fy(y + 26) * h),
                  round(fx(x - 24) * w):round(fx(x + 24) * w)]
        if not icon.size:
            return None
        gold = cv2.inRange(cv2.cvtColor(icon, cv2.COLOR_BGR2HSV), (12, 65, 107), (42, 255, 255))
        return (x, y) if .12 <= np.count_nonzero(gold) / gold.size <= .70 else None

    def army_refill_state(self, im, commander):
        """Bind native command and troop readbacks to the selected in-town Army."""
        header = self.outfit_commander(im, expected=commander)
        if not header or normalized(header) != normalized(commander):
            return None
        if self.army_refill_control(im) is None:
            # No gold Auto button may mean a full army or depleted reserves.
            # Identify the settled Army independently without authorizing Auto.
            if (self.local_navigation_heading(im) != "Army"
                    or self.find_text(im, r"^Outfit$", (1300, 728, 1534, 840)) is None
                    or self.army_auto_confirmation(im) is not None or self.native_tip_visible(im)):
                return None
        command = self.army_command_gauge(im)
        if not command:
            return None
        field = (600, 174, 1350, 435)
        tokens = self.read(im, *field) if command["used"] else ()
        counts = self.army_formation_counts(im, tokens, scoped=command["used"] == 0)
        if counts is not None:
            troop_count, formations = sum(counts), len(counts)
        else:
            rows = [row for row in self.armies(im) if normalized(row["name"]) == normalized(header)]
            if len(rows) != 1 or type(rows[0]["troop_count"]) is not int or rows[0]["troop_count"] == 0:
                return None
            troop_count = rows[0]["troop_count"]
            if not tokens:
                tokens = self.read(im, *field)
            formations = sum(640 <= x <= 1325 and 205 <= y <= 429
                             and re.fullmatch(r"0|[1-9]\d*(?:,\d{3})*", token.strip()) is not None
                             for token, x, y in tokens)
        return {"commander": header, "capacity": command["capacity"], "command_used": command["used"],
                "troop_count": troop_count, "formations": formations, "in_town": True}

    def army_formation_counts(self, im, tokens, *, scoped=False):
        """Read one quantity next to each gold shield in the selected formation."""
        left, top, right, bottom = 560, 180, 1370, 451
        height, width = im.shape[:2]
        patch = im[round(fy(top) * height):round(fy(bottom) * height),
                   round(fx(left) * width):round(fx(right) * width)]
        pixels = cv2.resize(patch, (right - left, bottom - top), interpolation=cv2.INTER_LINEAR)
        hsv = cv2.cvtColor(pixels, cv2.COLOR_BGR2HSV)
        gold = cv2.inRange(hsv, (10, 55, 100), (44, 255, 255))
        components = cv2.connectedComponentsWithStats(gold)[2][1:].tolist()
        shields = [(x + left, y + top + size_y / 2) for x, y, size_x, size_y, area in components
                   if 22 <= size_x <= 40 and 29 <= size_y <= 48 and 100 <= area <= 420
                   and any(8 <= sx - x <= 22 and 12 <= sy - y <= 29 and 3 <= sw <= 12 and 9 <= sh <= 23
                           for sx, sy, sw, sh, _ in components)]
        if not 1 <= len(shields) <= 3:
            return None
        counts, used = [], set()
        for x, y in shields:
            if scoped:
                value = self.read_fixed_line(im, (x + 45, y - 16, x + 111, y + 16), scale=3, minimum_score=.90)
            else:
                labels = [i for i, (_, dx, dy) in enumerate(tokens) if 42 <= dx - x <= 135 and abs(dy - y) <= 10]
                if len(labels) != 1 or labels[0] in used:
                    return None
                index = labels[0]
                value = tokens[index][0].strip()
                used.add(index)
            if not re.fullmatch(r"0|[1-9]\d*(?:,\d{3})*", value or ""):
                return None
            counts.append(int(value.replace(",", "")))
        return tuple(counts)

    def outfit_field_evidence(self, im):
        """Preserve scoped text for review without treating OCR tokens as a draft allocation."""
        return [{"text": text, "position": [round(x), round(y)]}
                for text, x, y in self.read(im, 335, 165, 1380, 635)]

    @staticmethod
    def outfit_save_control(im):
        """Locate the enabled gold check on the native Outfit field."""
        if not isinstance(im, np.ndarray):
            return None
        height, width = im.shape[:2]
        area = im[round(.80 * height):round(.95 * height), round(.895 * width):round(.979 * width)]
        if not area.size:
            return None
        icon = cv2.cvtColor(cv2.resize(area, (64, 64)), cv2.COLOR_BGR2HSV)
        gold = cv2.inRange(icon, (10, 60, 125), (42, 255, 255))
        check = cv2.inRange(icon, (12, 35, 210), (48, 175, 255))
        if (.58 <= np.count_nonzero(gold) / gold.size <= .76
                and all(np.count_nonzero(check[y:y + 3, x:x + 3]) >= 5
                        for x, y in ((18, 32), (23, 37), (27, 41), (31, 37), (37, 31)))):
            return (.9375, .875)
        return None

    def outfit_quantity_rows(self, im):
        """Read native quantities against their red removal controls, never the command gauge."""
        if self.outfit_save_control(im) is None:
            return None
        height, width = im.shape[:2]
        left, top, right, bottom = 250, 90, 1360, 650
        region = im[round(fy(top) * height):round(fy(bottom) * height),
                    round(fx(left) * width):round(fx(right) * width)]
        if not region.size:
            return None
        colors = cv2.resize(region, (right - left, bottom - top)).astype(np.int16)
        blue, green, red = np.moveaxis(colors, -1, 0)
        bright = (red > 95) & (red - green > 40) & (red - blue > 30)
        controls = [(left + x + w / 2, top + y + h / 2)
                    for x, y, w, h, area in cv2.connectedComponentsWithStats(bright.astype(np.uint8))[2][1:]
                    if 30 <= w <= 56 and 51 <= h <= 85 and area >= .74 * w * h]
        if not controls:
            return []
        tokens = self.read(im, left, top, right, bottom)
        number = r"(?:0|[1-9]\d*|[1-9]\d{0,2}(?:[,.]\d{3})+)"
        rows = []
        for x, y in sorted(controls, key=lambda control: (control[1], control[0])):
            numbers = [match.groups() for text, tx, ty in tokens
                       if 100 <= x - tx <= 212 and 4 <= y - ty <= 30
                       and (match := re.fullmatch(rf"({number})\s*/\s*({number})", text.strip()))]
            if len(numbers) != 1:
                return None
            count, maximum = (int(value.replace(",", "").replace(".", "")) for value in numbers[0])
            if maximum < count:
                return None
            rows.append({"count": count, "maximum": maximum, "remove": (x, y),
                         "rail": (x - 214, x - 48, y + 24)})
        return rows

    def outfit_reserve_status(self, im, *, expected=None):
        """Read the visible reserve strip without treating it as a complete inventory."""
        commander = self.outfit_commander(im) if expected is None else self.outfit_commander(im, expected=expected)
        if commander is None or (expected is not None and normalized(commander) != normalized(expected)):
            return None
        command = self.army_command_gauge(im)
        if command is None:
            return None
        strip = self.read(im, 95, 635, 1270, 804)
        labels = [(token.strip(), x) for token, x, y in strip if 738 <= y <= 764
                  and re.fullmatch(r"[^\W\d_]+(?:[ '\u2019-][^\W\d_]+)*", token.strip())]
        values = [(int(token.strip().replace(",", "")), x) for token, x, y in strip if 774 <= y <= 797
                  and re.fullmatch(r"\d+(?:,\d{3})*", token.strip())]
        if len(labels) < 2 or len({troop_key(label) for label, _ in labels}) != len(labels):
            return None
        reserves = {}
        positioned = []
        for label, x in labels:
            nearby = [value for value, vx in values if abs(vx - x) <= 22]
            reserves[label] = nearby[0] if len(nearby) == 1 else None
            if sum(text.strip() == "Positioned" and abs(px - x) <= 22 and 645 <= y <= 690
                   for text, px, y in strip) == 1:
                positioned.append(label)
        if not any(value is not None for value in reserves.values()):
            return None
        catalog = load_test5_catalog()
        costs = {label: unit.command_units for label in reserves if (unit := catalog.get(troop_key(label)))}
        return {"panel": "outfit_reserves", "commander": commander, "command": command,
                "visible_reserves": reserves, "positioned_labels": positioned,
                "reserve_points": {label: (x, 670) for label, x in labels},
                "complete_roster": False, "command_cost_hundredths": costs,
                "command_capacity_hundredths": command["capacity"] * COMMAND_UNITS_PER_POINT,
                "cost_source_build": TEST5_BUILD}

    def apothecary_title_line(self, im):
        """Read the title alone when detection joins it to the adjacent help icon."""
        return self.read_fixed_line(im, (154, 26, 369, 79), scale=2, minimum_score=.88) == "Apothecary"

    def treatment_draft(self, im):
        """Read the unsubmitted total, separately from rounded inventory and queue state."""
        actions = self.treatment_buttons(self.read(im, 570, 709, 1350, 779))
        if len(actions) != 2:
            return None
        return self.treatment_draft_tokens(self.read(im, 650, 605, 1370, 692))

    @staticmethod
    def treatment_buttons(tokens):
        boxes = {"Select all": (660, 965), "Treat": (990, 1350)}
        matches = {label: [(x, y) for text, x, y in tokens if text.strip() == label
                           and left <= x <= right and 709 <= y <= 779]
                   for label, (left, right) in boxes.items()}
        return {label: points[0] for label, points in matches.items() if len(points) == 1}

    @staticmethod
    def treatment_draft_tokens(tokens):
        cost, durations = [], []
        for token, x, y in tokens:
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

    def treatment_preview_grain(self, im):
        footer = self.treatment_footer(im)
        if footer["draft"] and footer["quote"] and footer["draft"]["grain_cost"] == footer["quote"][0]:
            return footer["quote"][0]
        if footer["active"] or "Select all" not in footer["buttons"]:
            return None
        # At zero selection the game removes Treat but still displays the exact zero quote and timer.
        tokens = self.read(im, 570, 601, 1380, 779)
        draft = self.treatment_draft_tokens(tokens)
        selection = self.treatment_selector_capacity(im) if draft and draft["grain_cost"] == 0 else None
        if selection and re.fullmatch(r"0(?:\.0{1,2})?", selection["selected"]):
            return 0
        return None

    def treatment_selector_capacity(self, im):
        """Read the selected command amount from the draft capacity display."""
        from maintenance_ui import NUMBER, count

        token = self.read_fixed_line(im, (666, 628, 892, 660), minimum_score=.88, scale=3)
        points = rf"{NUMBER}(?:\.[0-9]{{1,2}})?"
        match = re.fullmatch(rf"({points})\s*\+\s*({points})\s*/\s*({NUMBER})", token or "")
        if match is None:
            return None
        return {"used": match[1].replace(",", ""), "selected": match[2].replace(",", ""),
                "capacity": count(match[3])}

    def treatment_footer(self, im):
        """Share one footer read between queue state, draft cost, and action positions."""
        from maintenance_ui import treatment_quote

        tokens = self.read(im, 570, 601, 1380, 779)
        buttons = self.treatment_buttons(tokens)
        active = self.active_treatment_tokens(tokens)
        draft_panel = active is None and ("Treat" in buttons or "Select all" in buttons)
        draft = self.treatment_draft_tokens(tokens) if draft_panel else None
        if draft is None and draft_panel:
            # The combined footer can misread the price's comma or slash. Read both fields
            # in their own exact regions and keep the same grammar and frame for the quote.
            grain = self.read_fixed_line(im, (1007, 619, 1164, 666), scale=2, minimum_score=.88)
            duration = self.read_fixed_line(im, (1228, 620, 1360, 662), scale=2, minimum_score=.88)
            tokens = [(grain or "", 1080, 643), (duration or "", 1270, 643)]
            draft = self.treatment_draft_tokens(tokens)
        if draft is not None and not draft["grain_cost"] and "Treat" not in buttons:
            draft = None
        quote = treatment_quote(tokens) if draft is not None else None
        return {"active": active, "draft": draft, "quote": quote, "buttons": buttons}

    @staticmethod
    def treatment_action_enabled(im, point):
        x, y = point
        height, width = im.shape[:2]
        control = im[round(fy(y - 12) * height):round(fy(y + 12) * height),
                     round(fx(x - 65) * width):round(fx(x + 65) * width)]
        if not control.size:
            return False
        gold = cv2.inRange(cv2.cvtColor(control, cv2.COLOR_BGR2HSV), (11, 62, 110), (42, 255, 255))
        return np.count_nonzero(gold) >= gold.size / 4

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

    @staticmethod
    def commander_label(text):
        label = re.sub(r"^\d{1,2}\s*(?=[^\W\d_])", "", text.strip())
        key = normalized(label)
        if re.fullmatch(r"aragorn [il]{1,2}[,.]? king of men", key):
            return "Aragorn II, King of Men"
        if key in {"dain lronfoot", "dain iranfoot", "dein iranfoot"}:
            return "Dáin Ironfoot"
        return label

    def army_fight_seconds(self, im, row):
        """Read the countdown next to the red crossed-swords icon on this army row."""
        if not isinstance(im, np.ndarray) or not 100 <= row["y"] <= 645:
            return None
        y = row["y"] + 140
        height, width = im.shape[:2]
        icon = im[int(fy(y - 16) * height):int(fy(y + 16) * height),
                  int(fx(47) * width):int(fx(91) * width)]
        if not icon.size:
            return None
        red = cv2.inRange(cv2.cvtColor(icon, cv2.COLOR_BGR2HSV), (0, 105, 95), (13, 255, 255))
        if np.count_nonzero(red) < .18 * red.size:
            return None
        tokens = self.read(im, 84, y - 13, 175, y + 13)
        times = []
        for text, _, _ in tokens:
            match = re.fullmatch(r"(?:[×x]\s*[1]?\s*)?0[0D]:([0-5]\d)[:.]([0-5]\d)", text.strip())
            if match:
                times.append(60 * int(match[1]) + int(match[2]))
        return times[0] if len(times) == 1 and 0 < times[0] <= 300 else None

    def tracked_names_at_search_focus(self, im):
        """Read army-label text immediately above the native target focus."""
        return {normalized(self.commander_label(text)) for text, x, y in self.read(im, 965, 300, 1085, 396)
                if abs(x - 1022) <= 38 and 300 <= y <= 388}

    def focused_march(self, im):
        """Identify the displayed movement card without relying on a countdown."""
        route = self.focused_march_route(im)
        return {"commander": route["commander"], "coordinates": route["destination"]} if route else None

    def focused_march_route(self, im):
        card = self.read(im, 1010, 114, 1390, 328)
        names = [self.commander_label(text) for text, x, y in card
                 if 1030 <= x <= 1235 and 136 <= y <= 167
                 and re.fullmatch(r"(?:[0-9]{1,2}\s*)?[^\W\d_][^\d]{1,60}", text.strip())]
        places = []
        for text, x, y in card:
            if 1055 <= x <= 1380 and 294 <= y <= 317 and (m := re.fullmatch(r"([0-9]{1,4}),\s*([0-9]{1,4})", text.strip())):
                places.append((x, y, [int(m[1]), int(m[2])]))
        if len(names) != 1 or len(places) != 2:
            return None
        (x1, y1, source), (x2, y2, destination) = sorted(places)
        if x1 > 1190 or x2 < 1230 or abs(y1 - y2) > 8 or source == destination or self.screen(im) != "map":
            return None
        return {"commander": names[0], "source": source, "destination": destination}

    def current_sweep_finished(self, im, order):
        home, baseline = order.get("home"), order.get("report_badge_before")
        if home is None or type(baseline) is not int:
            return False
        badge = self.report_badge(im)
        if badge is None or badge <= baseline:
            return False
        route = self.focused_march_route(im)
        return bool(route and normalized(route["commander"]) == normalized(order["commander"])
                    and route["source"] == order["coordinates"] and route["destination"] == home)

    def observed_sweeping_marches(self, im):
        """Bind the focused army's movement card to its named on-map countdown."""
        card = self.focused_march(im)
        if card is None:
            return ()
        seconds = self.focused_march_countdown(im, card["commander"])
        return ({**card, "remaining_seconds": seconds},) if seconds is not None else ()

    def focused_march_countdown(self, im, commander):
        """Bind the focused movement card to a single matching map countdown."""
        overlay = self.read(im, 490, 145, 1000, 620)
        wanted = normalized(commander)
        markers = [(x, y) for text, x, y in overlay
                   if normalized(self.commander_label(text)) == wanted]
        clipped = not markers and len(wanted) >= 8 and wanted[0].isalpha()
        if clipped:
            # The portrait can cover the first glyph of the map label. The full
            # name still comes from the movement card. Roman I glyphs can read as l.
            suffix = "".join("[il]" * len(part) if re.fullmatch(r"i{1,4}", part) else re.escape(part)
                             for part in re.split(r"\b", wanted[1:]))
            markers = [(x, y) for text, x, y in overlay if re.fullmatch(suffix, normalized(text))]
        if len(markers) != 1:
            return None
        x, y = markers[0]
        times = [seconds for text, tx, ty in overlay if abs(tx - x) <= 20 and 10 <= ty - y <= 23
                 and (seconds := self.display_seconds(text)) is not None and seconds > 0]
        if len(times) != 1:
            return None
        remaining = times[0]
        if clipped and sum(seconds == remaining for _, seconds in self.march_shortcut_countdowns(im)) != 1:
            return None
        return remaining

    def active_march_shortcuts(self, im, latest_seconds):
        """Locate visible positive countdowns beside the regular army shortcut buttons."""
        return sorted((y for y, seconds in self.march_shortcut_countdowns(im)
                       if seconds <= latest_seconds), reverse=True)

    def prioritized_march_shortcuts(self, im, latest_seconds, known_portraits):
        """Look at unassigned rows first, keeping recognized older portraits as fallbacks."""
        rows = self.active_march_shortcuts(im, latest_seconds)
        known_rows = {self.matching_return_shortcut(im, portrait) for portrait in known_portraits}
        return sorted(rows, key=lambda y: y in known_rows)

    def march_shortcut_countdowns(self, im):
        """Locate each visible shortcut by its countdown in the map's left rail."""
        x0, top, x1, bottom = MARCH_SHORTCUT_TIMER_BOX
        tokens = self.read(im, x0, top, x1, bottom)
        labels = sorted((y, seconds) for text, x, y in tokens if 88 <= x <= 160 and top <= y < bottom
                        and (seconds := self.display_seconds(text)) is not None and seconds > 0)
        rows = []
        for y, seconds in labels:
            if rows and y - rows[-1][0][0] <= MARCH_SHORTCUT_ROW_TOLERANCE:
                rows[-1].append((y, seconds))
            else:
                rows.append([(y, seconds)])
        return [(sum(y for y, _ in row) / len(row), row[0][1]) for row in rows
                if len({seconds for _, seconds in row}) == 1]

    def march_rail(self, im):
        """Read the countdown and portrait for every visible row on one frame."""
        return [(y, seconds, self.march_shortcut_portrait(im, y))
                for y, seconds in self.march_shortcut_countdowns(im)]

    @staticmethod
    def march_shortcut_portrait(im, y):
        """Sample the portrait interior independently of countdown text and status color."""
        h, w = im.shape[:2]
        crop = im[round(fy(y - 26) * h):round(fy(y + 5) * h),
                  round(fx(48) * w):round(fx(75) * w)]
        if not crop.size:
            return None
        return cv2.resize(crop, (5, 5), interpolation=cv2.INTER_AREA).flatten().tolist()

    def outbound_shortcut_portrait(self, im, remaining):
        rows = [y for y, seconds in self.march_shortcut_countdowns(im) if abs(seconds - remaining) <= 1]
        return self.march_shortcut_portrait(im, rows[0]) if len(rows) == 1 else None

    def march_rail_frame(self, im):
        """Read countdowns and portrait variants once for this immutable map frame."""
        previous = getattr(self, "_march_rail_frame", None)
        if previous is not None and previous[0] is im:
            return previous[1]
        offset = MARCH_SHORTCUT_ROW_TOLERANCE / 2
        rows = []
        for y, seconds in self.march_shortcut_countdowns(im):
            samples = [pixels for delta in (0, -offset, offset)
                       if (pixels := self.march_shortcut_portrait(im, y + delta)) is not None]
            rows.append((y, seconds, np.asarray(samples, dtype=np.int16).reshape(-1, 75)))
        self._march_rail_frame = im, tuple(rows)
        return self._march_rail_frame[1]

    @staticmethod
    def march_shortcut_badge_bounds(im, y):
        if not isinstance(im, np.ndarray) or im.ndim != 3 or im.shape[0] < 360:
            return None
        height, width = im.shape[:2]
        center = fy(y)
        left, right = (round(x * width / 640) for x in (24, 36))
        top, bottom = (round((center + dy / 360) * height) for dy in (-17, -2))
        if not 0 <= top < bottom <= height or right <= left:
            return None
        return left, top, right, bottom

    @staticmethod
    def march_shortcut_status(im, y):
        """Read the native badge above the aligned timer. Unclear marks remain unknown."""
        box = Reader.march_shortcut_badge_bounds(im, y)
        if box is None:
            return None
        left, top, right, bottom = box
        badge = cv2.resize(im[top:bottom, left:right], (12, 15), interpolation=cv2.INTER_AREA)
        hue, saturation, light = cv2.split(cv2.cvtColor(badge, cv2.COLOR_BGR2HSV))
        inner = np.s_[2:11, 3:9]
        green = (hue >= 62) & (hue <= 100)
        red = (hue <= 8) | (hue >= 167)
        gold = (hue >= 10) & (hue <= 25)
        bright = light >= 175
        green_sword = np.count_nonzero((green & bright)[inner]) >= 7
        red_sword = np.count_nonzero((red & bright & (saturation >= 65))[inner]) >= 7
        flags = gold & (light >= 205)
        # The crossed flags have two bright ends with darker padding above them.
        gold_flags = (np.count_nonzero(flags[1:8, 3:5]) >= 3
                      and np.count_nonzero(flags[1:8, 6:9]) >= 3
                      and np.mean(light[:2, 3:9]) + 25 < np.mean(light[3:7, 3:9]))
        states = [state for state, present in (("returning_victory", green_sword),
                                               ("returning_defeat", red_sword), ("draw", gold_flags)) if present]
        if len(states) == 1:
            return states[0]
        colored = bright & (green | red) | flags
        if not states and np.count_nonzero(colored[inner]) < 4:
            return "marching"
        return None

    def march_rail_activity(self, im):
        """Read the visible rows from the same frame without opening any marcher."""
        previous = getattr(self, "_march_rail_activity", None)
        if previous is None or previous[0] is not im:
            states = tuple((y, seconds, self.march_shortcut_status(im, y))
                           for y, seconds, _ in self.march_rail_frame(im))
            self._march_rail_activity = im, states
        return self._march_rail_activity[1]

    def march_rail_matches(self, im, portraits):
        """Return exclusive portrait bindings, leaving identical and unreadable rows unassigned."""
        rows = self.march_rail_frame(im)
        by_portrait = {}
        claims = Counter()
        for key, portrait in portraits.items():
            signature = np.asarray(portrait, dtype=np.int16)
            if signature.shape != (75,):
                continue
            matches = [(y, seconds) for y, seconds, samples in rows
                       if np.any(np.mean(np.abs(samples - signature), axis=1) <= 14)]
            claims.update(y for y, _ in matches)
            if len(matches) == 1:
                by_portrait[key] = matches[0]
        return {key: (y, seconds) for key, (y, seconds) in by_portrait.items() if claims[y] == 1}

    def matching_return_shortcut(self, im, portrait):
        match = self.march_rail_matches(im, {0: portrait}).get(0)
        return match[0] if match is not None else None

    def unassigned_march_shortcuts(self, im, latest_seconds, known_portraits):
        """An independently identified march cannot be the newly sent army."""
        known = self.march_rail_matches(im, dict(enumerate(known_portraits)))
        excluded = {row for row, _ in known.values()}
        return sorted((row for row, seconds, _ in self.march_rail_frame(im)
                       if seconds <= latest_seconds and row not in excluded), reverse=True)

    @staticmethod
    def same_march_portrait(first, second):
        if first is None or second is None:
            return False
        first, second = np.asarray(first, dtype=np.int16), np.asarray(second, dtype=np.int16)
        return first.shape == second.shape == (75,) and float(np.abs(first - second).mean()) <= 14

    def target_power(self, im):
        values = []
        for token, x, y in self.order_text(im):
            if not (504 <= x <= 743 and 690 <= y <= 738):
                continue
            power = self.defender_power_label(token)
            if power is not None and (not power[1] or self.combat_level_label(power[1]) is not None):
                values.append(power[0])
        return values[0] if len(values) == 1 and values[0] > 0 else None

    @staticmethod
    def reward_amount(value):
        """Read a complete amount; an isolated zero is the only zero spelling."""
        if value is None or not re.fullmatch(r"0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+", value):
            return None
        return int(value.replace(",", ""))

    def battle_evidence(self, im):
        """Read a single consistent amount for each labelled or recognized reward."""
        observations = self.read(im, 460, 478, 1438, 645)
        text = [token.strip() for token, _, _ in observations]
        labels = {"Commander EXP": "commander_xp", "Fellowship EXP": "fellowship_xp",
                  "Ring EXP": "ring_xp", "Mathom Coin": "mathom_coins", "Mathom Coins": "mathom_coins",
                  "Gems": "gems", "Wood": "wood", "Stone": "stone", "Ore": "ore", "Grain": "grain", "Gold": "gold"}
        labelled = {}
        for label, key in labels.items():
            for line in text:
                if match := re.fullmatch(re.escape(label) + r"\s*[:+]?\s*([0-9,.]+)", line, re.IGNORECASE):
                    labelled.setdefault(key, []).append(self.reward_amount(match[1]))

        tiles = self.reward_tiles(im, observations) if "Reward" in text else {}
        rewards = {}
        for key in sorted(labelled.keys() | tiles.keys()):
            label_amounts = labelled.get(key, [])
            tile_amounts = tiles.get(key, [])
            if len(tile_amounts) > 1:
                continue
            amounts = {amount for amount in (*label_amounts, *tile_amounts) if amount is not None}
            if len(amounts) == 1:
                rewards[key] = amounts.pop()

        losses = [self.reward_amount(match[1]) for line in text
                  if (match := re.fullmatch(r"Total troop losses\s*:\s*([0-9,.]+)", line, re.IGNORECASE))]
        return rewards, losses[0] if len(losses) == 1 else None

    def open_experience_tooltip(self, im):
        """Read a labelled EXP tooltip opened by the player on a confirmed battle report."""
        tokens = self.read(im, 140, 308, 1400, 518)
        amounts = self.read(im, 491, 597, 1380, 628)
        keys = {"Commander EXP": "commander_xp", "Fellowship EXP": "fellowship_xp"}
        matches = []
        for title, x, y in tokens:
            if title not in keys or not 367 <= y <= 394:
                continue
            pattern = rf"([0-9,.]+) {title} gained"
            gains = [self.reward_amount(match[1]) for text, tx, ty in tokens
                     if abs(tx - x) <= 72 and 95 <= ty - y <= 125 and (match := re.fullmatch(pattern, text))]
            if len(gains) != 1 or gains[0] is None:
                continue
            tile = [self.reward_amount(text.strip()) for text, tx, _ in amounts if 125 <= tx - x <= 215]
            if tile == gains:
                matches.append({"type": keys[title], "amount": gains[0]})
        return matches[0] if len(matches) == 1 else None

    def reward_icons(self, im):
        """Yield each qualified report icon with its tile position."""
        height, width = im.shape[:2]
        for slot, x in enumerate((542, 665, 788, 911, 1033, 1156, 1279), 1):
            icon = im[round(fy(544) * height):round(fy(589) * height),
                      round(fx(x - 27) * width):round(fx(x + 27) * width)]
            if icon.size == 0:
                continue
            sampled = cv2.resize(icon, (9, 8), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(sampled, cv2.COLOR_BGR2GRAY)
            differences = np.packbits((gray[:, 1:] > gray[:, :-1]).ravel())
            signature = int.from_bytes(differences.tobytes(), "big")
            blue, green, red = sampled.mean((0, 1))
            kind = self.reward_signature(signature, green - blue, green - red)
            if kind is not None:
                yield slot, x, kind

    def open_reward_item_tooltip(self, im):
        """Identify a labelled item without inferring a quantity from its icon."""
        medal_slots = [slot for slot, _, kind in self.reward_icons(im) if kind == "mathom_medal"]
        if len(medal_slots) != 1:
            return None
        labels = {"mathom medal", "[mathom medal]"}
        matches = sum(token.strip().casefold() in labels for token, _, _ in self.read(im, 350, 87, 1415, 480))
        if matches != 1:
            return None
        return {"type": "mathom_medal", "tile": medal_slots[0], "amount": None}

    def reward_tiles(self, im, observations):
        """Keep each qualified reward tile distinct, including unresolved amounts."""
        thumbnail = im.shape[1] < 1000
        amounts = {}
        for _, x, kind in self.reward_icons(im):
            if kind not in REWARDS:
                continue
            if kind in {"commander_xp", "fellowship_xp"} and not any(
                    token.strip().casefold().endswith("xp") and abs(x - tx) <= 42 and 545 <= ty <= 570
                    for token, tx, ty in observations):
                continue
            candidates = [token.strip() for token, tx, ty in observations if abs(x - tx) <= 42 and 599 <= ty <= 624]
            amount = self.reward_amount(candidates[0]) if len(candidates) == 1 else None
            if amount is not None and thumbnail:
                # List OCR can drop or insert leading digits at observer thumbnail resolution.
                complete = self.read_fixed_line(im, (x - 46, 594, x + 46, 625), scale=3)
                if self.reward_amount(complete) != amount:
                    amount = None
            elif amount is None and len(candidates) <= 1:
                # A full tile crop can recover a legible positive amount. It cannot promote a clipped zero.
                box = (x - 44, 593, x + 44, 622)
                narrow = self.read_fixed_line(im, box, scale=3 if thumbnail else 2)
                amount = self.reward_amount(narrow) or None
            amounts.setdefault(kind, []).append(amount)
        return amounts

    @staticmethod
    def reward_signature(signature, green_blue, green_red):
        signatures = (
            ("commander_xp", (0x426B67C8C8E8E4AD, 0xE46967C8C8E8E4AD), (27, 35), (-8, 0)),
            ("fellowship_xp", (0xD675F74250D852D1, 0xD435F542D0D850D1), (28, 36), (-12, -4)),
            ("gems", (0xF7FBF9F9F9F3E3E3,), (25, 55), (50, 85)),
            ("stone", (0xF6F7F9F0F0F0E064,), (4, 18), (7, 25)),
            ("grain", (0xF6F6E4A4A5AAAECC,), (16, 32), (1, 16)),
            ("wood", (0xF3B773F8818EB086, 0xF3F773F8818EB086), (16, 26), (3, 12)),
            ("ore", (0xF6D7E3E3C6CC8C8D,), (2, 7), (12, 23)),
            ("gold", (0xF7F7F1D0F4F4F0E8, 0xF7F7F1F0F4F4F0E8), (38, 53), (-14, -2)),
            ("mathom_medal", (0xF0FC7AF9D9A1E9D1,), (-12, -6), (4, 12)),
        )
        matched = [key for key, bits, blue_bounds, red_bounds in signatures
                   if blue_bounds[0] <= green_blue <= blue_bounds[1]
                   and red_bounds[0] <= green_red <= red_bounds[1]
                   and any((signature ^ candidate).bit_count() <= 4 for candidate in bits)]
        return matched[0] if len(matched) == 1 else None

    def battle_detail(self, im):
        """Read the timestamp, location, displayed attacker and defender level."""
        if self.fast_report_ocr and self.scene_ocr is not None:
            header = " ".join(t for t, _, _ in self.read(im, 915, 23, 1438, 97, scene=True))
            actors = self.read(im, 532, 341, 1220, 396, scene=True)
            names = [token for token in actors if 532 <= token[1] <= 853 and 341 <= token[2] <= 388]
            levels = [token for token in actors if 1070 <= token[1] <= 1220 and 341 <= token[2] <= 396]
            if detail := self.parse_battle_detail(header, names, levels):
                return detail
        header = " ".join(t for t, _, _ in self.read(im, 915, 23, 1438, 97))
        names = self.read(im, 532, 341, 853, 388)
        levels = self.read(im, 1070, 341, 1220, 396)
        return self.parse_battle_detail(header, names, levels)

    def parse_battle_detail(self, header, names, levels):
        stamp = re.search(r"(\d{4})\s*[/.-]\s*(\d{2})\s*[/.-]\s*(\d{2})\s+(\d{2})\s*:\s*(\d{2})\s*:\s*(\d{2})\s*\(?UTC\)?", header)
        coords = re.search(r"\((\d{1,4})\s*[,.:]\s*(\d{1,4})\)", header)
        commanders = [self.commander_label(t) for t, _, _ in names if re.search(r"[^\W\d_]", t)]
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

    def chart_cell(self, im, center_y):
        """Read a single aligned casualty cell when the detector misses a short value."""
        h, w = im.shape[:2]
        readings = []
        for left in (712, 735):
            cell = im[round(fy(center_y - 15) * h):round(fy(center_y + 15) * h),
                      round(fx(left) * w):round(fx(784) * w)]
            if not cell.size:
                return None
            cell = cv2.resize(cell, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)

            def read_amount(image):
                result = self.infer(image)
                if (result.txts and len(result.txts) == 1 and result.scores and result.scores[0] >= .98
                        and re.fullmatch(r"\d+(?:,\d{3})*", result.txts[0])):
                    return result.txts[0]
                return None

            amount = read_amount(cell)
            if amount is None:
                gray = cv2.cvtColor(cell, cv2.COLOR_BGR2GRAY)
                contrast = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
                amount = read_amount(cv2.cvtColor(contrast, cv2.COLOR_GRAY2BGR))
            if amount is None:
                return self.chart_cell_contrast(im, center_y)
            readings.append(amount)
        return int(readings[0].replace(",", "")) if readings[0] == readings[1] else None

    def chart_cell_contrast(self, im, center_y):
        h, w = im.shape[:2]
        cell = im[round(fy(center_y - 17) * h):round(fy(center_y + 18) * h),
                  round(fx(743) * w):round(fx(791) * w)]
        if not cell.size:
            return None
        readings = []
        for gray in (cv2.cvtColor(cell, cv2.COLOR_BGR2GRAY), cell[:, :, 0]):
            contrast = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
            enlarged = cv2.resize(contrast, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            padded = cv2.copyMakeBorder(enlarged, 8, 8, 8, 8, cv2.BORDER_REPLICATE)
            result = self.infer(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR))
            if (not result.txts or len(result.txts) != 1 or not result.scores or result.scores[0] < .98
                    or not re.fullmatch(r"\d+(?:,\d{3})*", result.txts[0])):
                return None
            readings.append(result.txts[0])
        return int(readings[0].replace(",", "")) if readings[0] == readings[1] else None

    def battle_chart_losses(self, im, summary=None):
        """Only take the allied values from a positively identified Total overview."""
        if not self.battle_chart(im):
            return None
        if summary is not None:
            ally = self.read(im, 443, 312, 790, 358)
            enemy = self.read(im, 1030, 312, 1250, 363)
            if not any(normalized(self.commander_label(t)) == normalized(summary["commander"]) for t, _, _ in ally):
                return None
            levels = {int(match[1]) for text, _, _ in enemy
                      if (match := re.fullmatch(r"(\d{1,2})(?:\s+[^\d].*)?", text.strip()))}
            if not levels and isinstance(im, np.ndarray):
                value = self.read_fixed_line(im, (1037, 327, 1085, 353), minimum_score=.98, scale=5)
                if value and re.fullmatch(r"\d{1,2}", value):
                    levels.add(int(value))
            if levels != {summary["level"]}:
                return None
        rows = self.read(im, 410, 520, 820, 603)
        result = {}
        for label in ("Wounded", "Dead"):
            labels = [y for t, x, y in rows if x < 650 and t.strip() == label]
            if len(labels) != 1:
                return None
            values = [int(t.strip().replace(",", "")) for t, x, y in rows if x >= 685 and abs(y - labels[0]) < 11
                      and re.fullmatch(r"\d+(?:,\d{3})*", t.strip())]
            value = values[0] if len(values) == 1 else None
            if not values and summary is not None and isinstance(im, np.ndarray):
                value = self.chart_cell(im, labels[0])
            if value is None:
                return None
            result[label.lower()] = value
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
        return ref is not None and float(cv2.matchTemplate(c, cv2.resize(ref, (48, 48)).astype(np.float32),
                                                           cv2.TM_CCOEFF_NORMED)[0][0]) > 0.6


# ---------------------------------------------------------------- bot
FRAME = (1280, 720)              # coordinate frame for commands.json
OUTFIT = pt(1351, 728)
ARMY_LIST_TOP, ARMY_LIST_BOTTOM = 107, 815


class ScreenStalled(RuntimeError):
    pass


class WorkflowRecheck(RuntimeError):
    """A non-mutating transition exhausted its idle window."""


class Sweeper:
    jpeg_first_order = False
    order_frame_binding = None
    badge_before_send = None
    control_poll_seconds = .05

    def __init__(self, dev, reader, cfg, clock=time.time, sleep=time.sleep, once=False, commands=False,
                 monotonic=time.monotonic, maintenance_driver=None, fort_transfer_driver=None):
        self.d, self.r, self.cfg, self.now, self._sleep = dev, reader, cfg, clock, sleep
        self.monotonic = monotonic
        self.used, self.empty, self.plan, self.low = {}, {}, {}, 1
        self.once, self.commands = once, commands
        self.stop_file = os.environ.get("RTW_SWEEPER_STOP_FILE")
        self.plan_path = None
        self.local_home = None
        self.next_local_empty_recovery = 0
        self.local_search_pans = {}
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
        self.readiness_timeout_ms = deque(maxlen=256)
        self.input_seconds = 0.0
        self.phase_metrics = {}
        self.previous_input = None
        self.last_workflow_check = self.last_game_input = self.monotonic()
        self.next_control_poll = self.last_game_input
        self.workflow_recovering = False
        self.navigation_edge = None
        self.workflow_search_result = None
        self.frame_current = False
        self.completion_polls = {}
        self.march_rail_due = {}
        self.observed_outbound_overlap = ()
        self.maintenance_return_windows = {}
        self.early_return_focus = set()
        self.focused_return_orders = set()
        self.return_status_archives = deque(maxlen=32)
        self.return_rail_reveals = set()
        self.recall_offer_checks = set()
        self.fort_catalog = None
        self.fort_map_base = None
        self.sweep_fort_base = None
        self.sweep_fort_origin = None
        self.fort_search_retry = {}
        try:
            self.prior_fort_report = read_object(P("report.json"), {})
        except (OSError, ValueError):
            self.prior_fort_report = {}
        self.selected_army_frame = None
        self.selected_army_rows = ()
        self.report_opens = 0
        self.report_checks_without_match = 0
        self.outbound_report_fallback = None
        self.outbound_settle_order = None
        self.outbound_inspection = (None, [])
        self.march_rail_before_send = None
        self.input_trace_file = os.environ.get("RTW_SWEEPER_INPUT_TRACE")
        self.observer = None
        if os.environ.get("RTW_SWEEPER_OBSERVER") == "1":
            from observer_feed import ObserverFeed

            self.observer = ObserverFeed(P(".tmp/observer-feed"))
        self.trace_epoch = (time.time_ns() // 1_000_000) * 1000
        self.trace_inputs = 0
        self.input_awaiting_capture = None
        self.last_traced_scene = None
        self.decision_evidence = None
        if self.observer:
            from decision_evidence import DecisionEvidence

            self.decision_evidence = DecisionEvidence(P(".tmp/decision-evidence"))
        self.report_dwell_ms = deque(maxlen=256)
        self.report_open_to_exit_ms = deque(maxlen=256)
        self.quick_report_open_at = None
        self.army_dwell_ms = deque(maxlen=256)
        self.order_captures = deque(maxlen=256)
        self.order_ocr_calls = deque(maxlen=256)
        self.maintenance_dwell_ms = deque(maxlen=256)
        self.maintenance_visits = deque(maxlen=24)
        self.travel_observations = {}
        self.cache_key = None
        self.home_coordinates = None
        self.home_search_issue = None
        self.local_search_issue = None
        self.search_result = None
        self.search_probe_reason = ""
        self.search_probe_empty = False
        self.search_issue = None
        self.search_cursor_issue = None
        self.search_power_rejected_level = None
        self.search_observed_empty = False
        self.empty_search_due_at = 0.0
        self.search_observed_results = False
        self.search_remaining = None
        self.search_targets = OrderedDict()
        self.unreadable_search_targets = OrderedDict()
        self.empty_search_scopes = {}
        self.occupied_search_skips = 0
        self.reused_search_skips = 0
        self.visible_march_skips = 0
        self.map_pans = 0
        self.watch_phase = None
        self.last_watchdog = None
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
        self.fort_transfers = FortTransferJournal(P("fort_transfers.json"), self.binding)
        self.fort_transfer_driver = fort_transfer_driver
        self.last_fort_receipt_frame = None
        self.next_maintenance_check = None
        self.status_tasks = None
        self.finished_once = False
        self.exit_code = 0
        for receipt in self.journal["receipts"]:
            if receipt["binding"] == self.binding and receipt["reported_at"] + 1800 > clock():
                self.used[tuple(receipt["coordinates"])] = receipt["reported_at"] + 1800
        self.cmd, self.sent, self.log_lines = {}, [], []
        self.outfit_notice_revision = None
        self.idle_since, self.idle_total, self.started = None, 0.0, clock()
        self.stuck, self.state = 0, "starting"
        self.anchor, self.top_seen, self.last_im = None, 0, None
        self.local_owner = None
        self.source = None
        self.run_id = self.run_context = None
        self.version = SOURCE_AT_IMPORT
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
        self.wait_cancellable(s + self.cfg["lag_seconds"])

    def wait_cancellable(self, seconds):
        """Explicit delays still honor control and the current workflow budget."""
        remaining = max(0, seconds)
        while remaining > 0:
            self.workflow_checkpoint()
            step = min(remaining, self.control_poll_seconds)
            self._sleep(step)
            remaining -= step
        self.workflow_checkpoint()

    @contextmanager
    def watch_screen(self, phase, seconds, *, failed_evidence=None, reconcile=False, independent=False,
                     progress_seconds=None):
        previous = self.watch_phase
        now = self.monotonic()
        capture_at = self.capture_seconds
        ocr_at = getattr(self.r, "ocr_seconds", 0.0)
        adb_at = self.input_seconds
        self.watch_phase = {"phase": phase, "started": now, "deadline": now + seconds,
                            "parent": None if independent else previous, "progress_parent": previous,
                            "progress_seconds": progress_seconds,
                            "reconcile": reconcile or bool(previous and previous["reconcile"]),
                            "fingerprint": None, "unchanged_since": now,
                            "progress_at": now, "progress_seen": set(),
                            "mob": failed_evidence[1].get("mob") if failed_evidence else None,
                            "first_frame": self.trace_epoch + self.capture_count + int(not self.frame_current)}
        try:
            yield
        except (ScreenStalled, WorkflowRecheck, InputNotInvoked) as error:
            if failed_evidence and not isinstance(error, ObserverUnavailable):
                slot, details = failed_evidence
                self.retain_decision_evidence(slot, str(error), **details)
            raise
        finally:
            elapsed = self.monotonic() - now
            sample = self.phase_metrics.setdefault(phase, {
                name: deque(maxlen=80) for name in ("elapsed", "capture", "ocr", "adb_input")})
            sample["elapsed"].append(elapsed * 1000)
            sample["capture"].append((self.capture_seconds - capture_at) * 1000)
            sample["ocr"].append((getattr(self.r, "ocr_seconds", 0.0) - ocr_at) * 1000)
            sample["adb_input"].append((self.input_seconds - adb_at) * 1000)
            self.watch_phase = previous

    def check_dwell(self, now=None):
        phase = self.watch_phase
        now = self.monotonic() if now is None else now
        while phase is not None:
            if now >= phase["deadline"]:
                self.last_watchdog = {"phase": phase["phase"], "elapsed_seconds": round(now - phase["started"], 2),
                                      "unchanged_seconds": round(now - phase["unchanged_since"], 2),
                                      "screen_fingerprint": phase["fingerprint"]}
                raise ScreenStalled(f'{phase["phase"]} exceeded its screen time budget')
            phase = phase["parent"]

    def workflow_checkpoint(self, *, fresh_control=False, allow_yield=True):
        """Check shared deadlines without reading the plan on every OCR region."""
        now = self.monotonic()
        if fresh_control or (self.revision is not None and now >= self.next_control_poll):
            self.action_allowed()
            now = self.monotonic()
        self.check_dwell(now)
        phase = self.watch_phase
        if allow_yield and now >= self.workflow_yield_at():
            mob = phase["mob"]
            if mob is not None:
                self.used[mob[1]] = self.now() + 60
            raise WorkflowRecheck(f"ten seconds without input or verified progress during {phase['phase']}")

    def workflow_yield_at(self):
        phase = self.watch_phase
        if (phase is not None and not phase["reconcile"] and not self.workflow_recovering
                and (self.run_context or {}).get("mode") == "continuous"
                and self.journal["pending"] is None and self.maintenance.pending is None):
            return self.workflow_check_at()
        return float("inf")

    def mark_workflow_progress(self, identity):
        phase = self.watch_phase
        while phase is not None:
            if identity not in phase["progress_seen"]:
                phase["progress_seen"].add(identity)
                phase["progress_at"] = self.monotonic()
                if phase["progress_seconds"] is not None:
                    phase["deadline"] = max(phase["deadline"], phase["progress_at"] + phase["progress_seconds"])
            phase = phase["progress_parent"]

    def mark_verified_army_progress(self, name):
        phase = self.watch_phase
        if phase is None or phase["phase"] != "army selection":
            return
        completed = phase.setdefault("verified_armies", set())
        if name not in completed:
            completed.add(name)
            self.mark_workflow_progress(("army", normalized(name)))
            phase["deadline"] = max(phase["deadline"], self.monotonic() + 6)

    def is_current_frame(self, frame):
        if frame is None or not self.frame_current or frame is not self.last_im:
            return False
        if self.order_frame_binding is None:
            return True
        binding, received_at = self.order_frame_binding
        return self.d.raw_supported and binding == self.order_device_binding() and self.monotonic() - received_at <= 1.5

    def invalidate_capture(self):
        self.frame_current = False
        self.order_frame_binding = None
        self.selected_army_frame, self.selected_army_rows = None, ()
        invalidate = getattr(self.r, "invalidate_frame", getattr(self.r, "invalidate", None))
        if invalidate is not None:
            invalidate()

    def input(self, operation, *args, ready=None, mutation=False, verified_frame=None, dispatch_order=None):
        if ready is None:
            ready = time.perf_counter_ns()
        try:
            self.workflow_checkpoint(fresh_control=True, allow_yield=not mutation)
        except (ControlChanged, ScreenStalled) as error:
            if mutation:
                raise InputNotInvoked(str(error)) from error
            raise
        if (mutation or verified_frame is not None) and not self.is_current_frame(verified_frame):
            raise InputNotInvoked("Verified input frame is missing or stale")
        if self.observer:
            phase = self.watch_phase["phase"] if self.watch_phase else None
            frame_id = self.trace_epoch + self.capture_count if self.frame_current else None
            if not self.observer.permit_input(phase, frame_id):
                raise ObserverUnavailable("Observer could not record the next input")
        prior_frame_current = self.frame_current
        self.invalidate_capture()
        invoked = time.perf_counter_ns()
        self.ready_ms.append((invoked - ready) / 1_000_000)
        if self.previous_input is not None:
            self.input_gap_ms.append((invoked - self.previous_input) / 1_000_000)
        self.previous_input = invoked
        self.last_game_input = self.monotonic()
        try:
            operation(*args)
        except (Exception, KeyboardInterrupt):
            self.trace_input(operation, args, invoked, ready, mutation, prior_frame_current, "unconfirmed",
                             dispatch_order=dispatch_order)
            raise
        else:
            self.trace_input(operation, args, invoked, ready, mutation, prior_frame_current, "sent",
                             dispatch_order=dispatch_order)

    def trace_input(self, operation, args, invoked, ready, mutation, prior_frame_current, result, *, dispatch_order=None):
        elapsed_ms = (time.perf_counter_ns() - invoked) / 1_000_000
        self.input_seconds += elapsed_ms / 1000
        path = self.input_trace_file
        if not path and not self.observer:
            return
        phase = self.watch_phase or {}
        self.trace_inputs += 1
        input_id = f"{self.trace_epoch}:{self.trace_inputs}"
        self.input_awaiting_capture = input_id
        issued_at = self.now() - elapsed_ms / 1000
        frame_id = self.trace_epoch + self.capture_count if prior_frame_current else None
        operation_name = operation.__name__
        dispatch = {}
        if dispatch_order is not None:
            source = self.source or {}
            dispatch = {"dispatch_order": dispatch_order, "run_id": self.run_id,
                        "runner_revision": source.get("git_revision") or source.get("source_sha256")}
        if self.decision_evidence:
            self.decision_evidence.record_input(frame_id, input_id=input_id, at=issued_at, operation=operation_name,
                                                position=args, mutation=mutation, result=result)
        self.observe_event("input", at=issued_at, input_id=input_id, frame=frame_id,
                           operation=operation_name, position=args, mutation=mutation,
                           result=result, phase=phase.get("phase"),
                           ready_time=issued_at - (invoked - ready) / 1_000_000_000, **dispatch)
        if not path:
            return
        row = {"at": issued_at, "phase": phase.get("phase"), "state": self.state,
               "action": operation_name, "args": args, "result": result,
               "frame": self.capture_count, "fingerprint": phase.get("fingerprint"),
               "frame_id": frame_id, "input_id": input_id,
               "dispatch_ms": round(elapsed_ms, 2), **dispatch}
        try:
            if os.path.exists(path) and os.path.getsize(path) >= 256_000:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")
        except OSError:
            pass

    def observe_event(self, kind, **fields):
        if self.observer:
            if self.watch_phase:
                fields.setdefault("phase", self.watch_phase["phase"])
            if self.frame_current:
                fields.setdefault("frame", self.trace_epoch + self.capture_count)
            self.observer.event(kind, **fields)

    def observe_scene(self, frame, label):
        if self.is_current_frame(frame) and label in ("map", "search", "armies", "reports", "Apothecary",
                                                      "Barracks", "Conscript", "Army", "Outfit", "land overview"):
            self.mark_workflow_progress(("scene", label))
        if self.observer and frame is self.last_im and self.frame_current:
            key = (self.trace_epoch + self.capture_count, label)
            phase = self.watch_phase["phase"] if self.watch_phase else None
            if key != self.last_traced_scene and self.observer.scene(*key, at=self.now(), phase=phase):
                self.last_traced_scene = key

    def annotate_decision_frame(self, frame, key, *, keep_for_phase=False, **fields):
        if self.decision_evidence and frame is self.last_im and self.frame_current:
            self.decision_evidence.annotate(self.trace_epoch + self.capture_count, key, fields,
                                            keep_for_phase=keep_for_phase)

    def read_decision_gate(self, frame, name, read, describe):
        collect = getattr(self.r, "collect_examined_regions", None)
        if self.decision_evidence is None or collect is None or not self.is_current_frame(frame):
            return read()
        frame_id = self.trace_epoch + self.capture_count
        with collect() as regions:
            result = read()
        if self.is_current_frame(frame):
            matched, interpretation = describe(result)
            self.decision_evidence.record_gate(frame_id, name, matched=matched, interpretation=interpretation, regions=regions)
        return result

    def retain_decision_evidence(self, slot, reason, *, current_only=False, first_frame=None, **fields):
        if not self.decision_evidence:
            return
        phase = self.watch_phase or {}
        last = self.trace_epoch + self.capture_count
        first = last if current_only else phase.get("first_frame", last)
        if first_frame is not None:
            first = first_frame
        source = self.source or {}
        case = {"at": self.now(), "reason": reason, "phase": phase.get("phase"), "run_id": self.run_id,
                "git_revision": source.get("git_revision"), "source_sha256": source.get("source_sha256"),
                "plan_revision": self.revision, "session_id": self.plan.get("session_id"),
                "config_sha256": (self.run_context or {}).get("config_sha256"), "decision": fields}
        self.decision_evidence.retain(slot, case, first_frame=first, last_frame=last)

    def observe_maintenance(self, kind, subject, reason):
        if reason == "maintenance verified":
            receipt = self.maintenance.data["receipts"][-1]
            self.mark_workflow_progress(("maintenance receipt", receipt["at"]))
            if self.watch_phase and self.watch_phase["phase"] in ("maintenance", "maintenance reconciliation"):
                # Native acceptance starts the bounded exit, independently of time spent preparing the action.
                self.watch_phase["deadline"] = max(self.watch_phase["deadline"], self.monotonic() + 10)
            self.observe_event("progress", verified=True, id=f"maintenance:{receipt['at']}", reason=reason)
            self.retain_decision_evidence("maintenance-submitted", reason, kind=kind, subject=subject, receipt=receipt)
        else:
            self.observe_event("maintenance_observation", reason=reason)
            if self.maintenance.pending or any(detail in reason for detail in (
                    "unreadable", "could not be verified", "could not be paired", "unavailable",
                    "outside plan limits", "differs", "quote changed",
                    "wounded roster uses")):
                slot = f"{kind}-refused" if kind in ("heal", "training") else "maintenance-refused"
                self.retain_decision_evidence(slot, reason, kind=kind, subject=subject,
                                              pending=self.maintenance.pending)

    def tap(self, p, delay=0, *, mutation=False, verified_frame=None):
        self.input(self.d.tap, *p, mutation=mutation, verified_frame=verified_frame)
        if delay:
            self.wait(delay)

    def swipe(self, start, end, ms=450, *, verified_frame=None):
        self.input(self.d.swipe, start, end, ms, verified_frame=verified_frame)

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
        self.invalidate_capture()
        self.workflow_checkpoint()
        start = self.monotonic()
        budget = float("inf")
        phase = self.watch_phase
        while phase is not None:
            budget = min(budget, phase["deadline"] - start)
            phase = phase["parent"]
        capture = getattr(self.d, "capture_within", None)
        try:
            image = capture(budget) if capture is not None and budget != float("inf") else self.d.shot()
        except TimeoutExpired as error:
            self.workflow_checkpoint()
            if self.watch_phase is not None:
                raise ScreenStalled(f'{self.watch_phase["phase"]} screenshot transport timed out') from error
            raise
        return self.record_frame(image, start, getattr(self.d, "capture_transport_ms", None),
                                 getattr(self.d, "capture_decode_ms", None))

    def record_frame(self, image, start, transport_ms, decode_ms):
        self.selected_army_frame = None
        self.selected_army_rows = ()
        self.last_im = recognition_frame(image, self.cfg.get("ocr_width"))
        if isinstance(image, np.ndarray):
            # Evidence workers may retain either image after the next input or capture.
            image.setflags(write=False)
            self.last_im.setflags(write=False)
        self.last_frame_at = self.now()
        self.frame_received_at = self.monotonic()
        self.capture_seconds += self.frame_received_at - start
        self.capture_count += 1
        if self.decision_evidence and isinstance(image, np.ndarray):
            self.decision_evidence.capture(self.trace_epoch + self.capture_count, image, self.last_im.shape,
                                           at=self.last_frame_at, after_input=self.input_awaiting_capture,
                                           phase=self.watch_phase["phase"] if self.watch_phase else None)
        if transport_ms is not None:
            self.capture_transport_ms.append(transport_ms)
            self.capture_decode_ms.append(decode_ms)
        if self.observer:
            self.observer.capture(self.trace_epoch + self.capture_count, self.last_im,
                                  at=self.last_frame_at, after_input=self.input_awaiting_capture,
                                  phase=self.watch_phase["phase"] if self.watch_phase else None)
            self.observe_event("timing", stage="capture", frame=self.trace_epoch + self.capture_count,
                               elapsed_ms=(self.monotonic() - start) * 1000)
        self.input_awaiting_capture = None
        phase = self.watch_phase
        if phase is not None and isinstance(self.last_im, np.ndarray):
            thumbnail = cv2.resize(self.last_im, (32, 18), interpolation=cv2.INTER_AREA)
            fingerprint = hashlib.blake2s((thumbnail // 16).tobytes(), digest_size=8).hexdigest()
            if fingerprint != phase["fingerprint"]:
                phase.update(fingerprint=fingerprint, unchanged_since=self.monotonic())
        self.frame_current = True
        try:
            self.workflow_checkpoint()
        except (ControlChanged, ScreenStalled):
            self.invalidate_capture()
            raise
        return self.last_im

    def save_state(self):
        write_json("state.json", self.st)

    def report(self, state=None, *, sweep_block=None):
        """Facts only: what was done and what the armies look like. Decisions are made elsewhere."""
        self.state = state or self.state
        t = self.now()
        idle = self.idle_total + (t - self.idle_since if self.idle_since else 0)
        lv = {}
        for s in self.sent:
            lv[str(s[2])] = lv.get(str(s[2]), 0) + 1
        session_id = self.plan.get("session_id")
        session = self.journal["sessions"].get(session_id, {})
        if session.get("binding") != self.binding:
            session = {}
        totals = session.get("totals")
        if totals is None:
            totals = metrics()
            for battle in self.journal["receipts"]:
                if battle["binding"] == self.binding and battle["reported_at"] >= self.started:
                    record_metrics(totals, battle)
        rewards = reward_totals(totals)
        totals = {**totals, "rewards": rewards}
        requested_concurrency = self.concurrency()
        run_minutes = max(0, (t - session.get("started_at", self.started)) / 60)
        completions = sum(totals["outcomes"].values())
        tracked = [march for march in self.journal["marches"] if march["binding"] == self.binding]
        active = [march for march in tracked if not march.get("dispatch_unverified")]
        outbound = outbound_marches(active, t)
        maintenance = self.maintenance.data
        supported_maintenance, unsupported_maintenance = self.maintenance_kinds()
        ledger = maintenance["sessions"].get(session_id, {})
        maintenance_totals = ledger.get("totals", {}) if ledger.get("binding") == self.binding else {}
        maintenance_receipts = [row for row in maintenance["receipts"]
                                if row["binding"] == self.binding and row["session_id"] == session_id]
        maintenance_schedule = self.maintenance.schedule(session_id, self.revision)["entries"]
        data = {"session_id": session_id, "verified_session": totals, "runner_source": self.source,
                "effective_plan_revision": self.revision,
                "actions": self.action_status(supported_maintenance | unsupported_maintenance,
                                              maintenance_schedule, t, sweep_block),
                "verified_reward_rates": reward_rates(totals, t), "confirmed_marches": active,
                "unconfirmed_dispatches": [march for march in tracked if march.get("dispatch_unverified")],
                "unverified_past_sweeps": [entry for session in self.journal["sessions"].values()
                                           for entry in session.get("unverified_battles", [])
                                           if entry["binding"] == self.binding][-100:],
                "verified_sweeps_per_session_minute": round(completions / run_minutes, 3) if run_minutes else None,
                "premium_from_sweeps": {key: rewards[key] for key in ("mathom_coins", "gems")},
                "maintenance": {"status": "pending verification" if self.maintenance.pending else
                                "adapter available" if self.maintenance_driver else "live adapter unavailable",
                                "pending": self.maintenance.pending, "unresolved": maintenance["unresolved"],
                                "receipts": maintenance_receipts[-20:],
                                "unsupported_kinds": sorted(unsupported_maintenance),
                                "scheduled_checks": maintenance_schedule,
                                "recent_visits": list(self.maintenance_visits),
                                "healed_troops_submitted": maintenance_totals.get("heal_units"),
                                "treatments_started_without_verified_headcount": maintenance_totals.get(
                                    "heal_jobs_unknown_headcount", 0),
                                "healing_spend": maintenance_totals.get("heal_spend"),
                                "refilled_troops": maintenance_totals.get("refill_units"),
                                "speedups_used": maintenance_totals.get("speedups"),
                                "return_speedups_used": maintenance_totals.get("recall_speedups"),
                                "return_gems_spent": maintenance_totals.get("recall_gems"),
                                "return_speedup_status": (
                                    "adapter unavailable" if self.plan.get("recall_speedups", {}).get("enabled")
                                    and (not self.maintenance_driver or "recall_speedup" not in self.maintenance_driver.kinds)
                                    else None),
                                "training": {"units_submitted": maintenance_totals.get("trained"),
                                             "spend": maintenance_totals.get("training_spend")},
                                "levy": {"status": ("disabled" if not self.plan.get("levy", {}).get("enabled")
                                                     else "adapter available" if self.maintenance_driver
                                                     and "levy" in self.maintenance_driver.kinds
                                                     else "Gold Levy adapter unavailable"),
                                         "claims": maintenance_totals.get("levy_claims"),
                                         "gold": maintenance_totals.get("levy_gold"),
                                         "gems_spent": maintenance_totals.get("levy_gems")},
                                "spend_basis": "verified draft costs" if self.maintenance_driver and any(
                                    receipt.get("verified_ui") is True for receipt in maintenance["receipts"]
                                    if receipt.get("session_id") == session_id) else None},
                "scheduler": {"phase": self.watch_phase["phase"] if self.watch_phase else None,
                              "oldest_active_eta": min((march["eta_at"] for march in outbound), default=None),
                              "next_report_check": self.next_report_at(),
                              "next_maintenance_check": self.next_maintenance_check,
                              "last_watchdog": self.last_watchdog},
                "observer": self.observer.status() if self.observer else None,
                "trace_epoch": self.trace_epoch,
                "decision_evidence": self.decision_evidence.status() if self.decision_evidence else None,
                "forts": {"enabled": self.plan.get("forts", {}).get("enabled", False),
                          "survey_priority": self.fort_survey_priority(),
                          "catalog": self.fort_catalog,
                          "transfer_adapter": "available" if self.fort_transfer_driver else "unavailable",
                          "transfer_reason": (None if self.fort_transfer_driver else
                                              "native named origin and post-Move route/arrival reader unavailable"),
                          "active_transfers": self.fort_transfers.active(),
                          "stationed": self.fort_transfers.stations(),
                          "sweep_base": self.sweep_fort_base,
                          "recent_transfers": self.fort_transfers.orders()[-20:],
                          "reserved_stamina": self.fort_transfers.reserved_stamina(session_id)},
                "requested_concurrency": requested_concurrency,
                "confirmed_concurrency": len(outbound),
                "peak_verified_outbound_concurrency": session.get("peak_concurrent", 0),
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
                "timings": {"captures": self.capture_count, "manual_map_pans": self.map_pans,
                            "occupied_search_skips": self.occupied_search_skips,
                            "reused_search_skips": self.reused_search_skips,
                            "visible_march_skips": self.visible_march_skips,
                            "quick_report_dwell": self.sample_summary(self.report_dwell_ms),
                            "verified_report_to_exit": self.sample_summary(self.report_open_to_exit_ms),
                            "report_opens": self.report_opens,
                            "report_checks_without_match": self.report_checks_without_match,
                            "army_order_dwell": self.sample_summary(self.army_dwell_ms),
                            "submitted_order_sample_count": len(self.order_captures),
                            "captures_per_submitted_order": list(self.order_captures),
                            "ocr_calls_per_submitted_order": list(self.order_ocr_calls),
                            "maintenance_dwell": self.sample_summary(self.maintenance_dwell_ms),
                            "capture_seconds": round(self.capture_seconds, 2),
                            "capture_transport": self.sample_summary(self.capture_transport_ms),
                            "capture_decode": self.sample_summary(self.capture_decode_ms),
                            "ocr_calls": getattr(self.r, "ocr_calls", 0),
                            "exact_crop_cache_hits": getattr(self.r, "ocr_cache_hits", 0),
                            "ocr_seconds": round(getattr(self.r, "ocr_seconds", 0.0), 2),
                            "decision_ready_to_input": self.sample_summary(self.ready_ms),
                            "inter_input": self.sample_summary(self.input_gap_ms),
                            "screen_observation": self.sample_summary(self.readiness_ms),
                            "screen_observation_timeout": self.sample_summary(self.readiness_timeout_ms),
                            "screen_phases": {phase: {name: self.sample_summary(values) for name, values in times.items()}
                                              for phase, times in self.phase_metrics.items()}},
                "log": self.log_lines[-40:]}
        data["actions"] = reported_actions(data)
        if self.run_id:
            data.update(run_id=self.run_id, run_context=self.run_context,
                        effective_plan=self.plan if self.revision else None)
        try:
            write_json("report.json", data)
            if self.last_im is not None and t - self.last_snapshot >= 15:
                cv2.imwrite(P("latest.jpg"), cv2.resize(self.last_im, FRAME, interpolation=cv2.INTER_AREA),
                            [cv2.IMWRITE_JPEG_QUALITY, 70])
                self.last_snapshot = t
        except OSError:
            pass

    def updated(self):
        try:
            return runner_source_times(SOURCE_FOLDER) != self.version
        except OSError:
            return True

    def reload(self):
        previous_revision = self.revision
        try:
            plan = load_plan(self.plan_path)
        except (ValueError, OSError) as error:
            self.plan, self.revision, self.plan_error = {}, None, str(error)
        else:
            self.plan, self.revision, self.plan_error = plan, plan_revision(plan), None
        if self.revision != previous_revision:
            self.status_tasks = None
            self.next_maintenance_check = None
            self.empty_search_due_at = 0.0

    def stop_requested(self):
        return bool(self.stop_file and os.path.isfile(self.stop_file))

    def action_allowed(self):
        """Check the live plan before each tap or swipe, without adopting edits mid-action."""
        if self.stop_requested():
            raise ControlChanged("Stop requested")
        try:
            fresh = load_plan(self.plan_path)
        except (ValueError, OSError) as error:
            raise ControlChanged(f"Plan unreadable: {error}") from error
        if self.updated():
            raise ControlChanged("RTA source changed; restart from a tested revision")
        if fresh.get("paused") or plan_revision(fresh) != self.revision:
            raise ControlChanged("Plan paused or changed")
        self.next_control_poll = self.monotonic() + self.control_poll_seconds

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

    def leave_known_screen(self, frame):
        if not self.is_current_frame(frame):
            return None
        screen = self.search_scene(frame)
        if screen == "map" and self.r.army_order_footer_visible(frame):
            frame = self.wait_for_search_surface()
            if frame is None:
                return None
            screen = self.search_scene(frame)
        if screen == "armies":
            frame = self.leave_army_search(frame)
            if frame is None:
                return None
            screen = self.search_scene(frame)
        if screen == "map":
            return frame
        if screen in ("search", "other search"):
            self.tap(pt(900, 560), verified_frame=frame)
        elif screen == "reports":
            self.tap(BACK, verified_frame=frame)
        else:
            return None
        return self.wait_for_screen("map", limit=3)

    def leave_army_search(self, frame):
        """After Back, preserve a Mobs panel that the client has already restored."""
        if not self.is_current_frame(frame) or not self.is_army_screen(frame):
            return None
        self.tap(BACK, verified_frame=frame)
        return self.wait_for_search_surface()

    def wait_for_search_surface(self, *, limit=5):
        def settled(image):
            if self.r.army_order_footer_visible(image):
                self.observe_scene(image, "order footer closing")
                return False
            scene = self.search_scene(image)
            if scene in ("map", "search"):
                self.observe_scene(image, scene)
                return True
            return False

        return self.wait_for(settled, limit=limit)

    def recover_native_map(self, frame, *, preserve_search=False):
        """Use one guarded, observed navigation edge at a time from the current frame."""
        classify = getattr(self.r, "navigation_view", None)
        if classify is None or frame is not None and not self.is_current_frame(frame):
            return None
        accepted = {"map", "search"} if preserve_search else {"map"}
        still_closing = getattr(self.r, "navigation_still_closing", None)

        def observe(image):
            if self.navigation_edge is not None:
                source, _ = self.navigation_edge
                if still_closing is not None and still_closing(image, source):
                    return NavigationView(source)
            return classify(image, lambda: self.search_scene(image))

        def matches_parent(image, view, source, header):
            changed = view.screen != source or self.navigation_header_changed(header, self.r.recovery_header(image))
            return view.screen in accepted or recognized_recovery_transition(source, view.screen, changed)

        # Cleanup has its own progress window after the operation's preparation budget ends.
        with self.watch_screen("recover native map", 10, independent=True,
                               failed_evidence=("navigation-refused", {})):
            frame = self.shot() if frame is None else frame
            current = observe(frame)
            if self.navigation_edge is not None and matches_parent(frame, current, *self.navigation_edge):
                self.navigation_edge = None
            visited = []
            while self.is_current_frame(frame):
                if current.screen in accepted:
                    self.navigation_edge = None
                    self.observe_scene(frame, current.screen)
                    return frame
                if self.journal["pending"] is not None:
                    return None
                pending = self.maintenance.pending
                if pending is not None:
                    parent = PENDING_MAINTENANCE_BACK.get(pending.get("kind"))
                    if (parent is None or pending.get("binding") != self.binding or current.action != "back"
                            or current.point is None or current.screen not in {"settlement", parent}):
                        return None
                if self.navigation_edge is not None or current.screen == "blocked modal":
                    # The previous Back/Close may still be taking effect. A fresh observation
                    # can settle it; a second input against the old screen cannot.
                    break
                if current.point is None and current.screen == "unknown":
                    break
                header = self.r.recovery_header(frame) if current.point is not None else None
                if header is not None and any(
                    screen == current.screen and (
                        screen not in ("unknown", "reports") or not self.navigation_header_changed(header, old))
                    for screen, old in visited
                ):
                    break
                if header is not None:
                    visited.append((current.screen, header))
                    self.navigation_edge = (current.screen, header)
                    try:
                        self.tap(current.point, verified_frame=frame)
                    finally:
                        if self.frame_current:
                            self.navigation_edge = None
                arrived = None

                def read_parent(image):
                    view = observe(image)
                    return view, matches_parent(image, view, current.screen, header)

                def observed(image):
                    nonlocal arrived
                    if header is not None:
                        view, ready = self.read_decision_gate(
                            image, "native_navigation_parent", lambda: read_parent(image),
                            lambda result: (result[1], f"{current.screen} parent verification observed {result[0].screen}"),
                        )
                    else:
                        view = observe(image)
                        ready = view.screen in accepted or view.point is not None
                    if not ready:
                        return False
                    arrived = view
                    return True

                remaining = self.watch_phase["deadline"] - self.monotonic()
                if remaining <= 0:
                    break
                frame = self.wait_for(observed, limit=remaining)
                if not self.is_current_frame(frame) or arrived is None:
                    break
                self.navigation_edge = None
                current = arrived
                self.observe_scene(frame, current.screen)
                self.mark_workflow_progress(("navigation", current.screen, len(visited)))
                self.watch_phase["deadline"] = self.monotonic() + 10
            self.retain_decision_evidence("navigation-refused", "no verified path to the map", screen=current.screen)
        return None

    @staticmethod
    def navigation_header_changed(before, after):
        return np.count_nonzero(cv2.absdiff(before, after) > 20) > 35

    def recover_owned_overworld(self, owner, home, *, frame=None, allow_neutral_map=False):
        """Reach the selected home, or a centered map that still needs native Search verification."""
        if not owner or home is None:
            return None
        frame = frame if self.is_current_frame(frame) else self.shot()
        frame = self.recover_native_map(frame)
        if not self.is_current_frame(frame):
            return None
        expected = ("settlement", tuple(home))
        if self.r.map_selection(frame) == expected:
            return frame
        if self.journal["pending"] is not None or self.maintenance.pending is not None:
            return None
        shortcut = self.r.castle_icon(frame)
        if shortcut:
            point = CASTLE
        else:
            label = self.r.centered_settlement_label(frame, owner)
            if label is None:
                return None
            point = pt(label[0], label[1] + 90)
        self.tap(point, verified_frame=frame)

        def arrived(image):
            if self.search_scene(image) != "map" or self.r.army_order_footer_visible(image):
                return False
            selection = self.r.map_selection(image)
            if selection == expected:
                return True
            # The home shortcut can center the map without opening a settlement card.
            return (allow_neutral_map and shortcut and selection == ("neutral", None)
                    and self.r.world_map_menu_visible(image) and not self.r.castle_icon(image))

        return self.wait_for(arrived, limit=4)

    def recover_with_visible_back(self, frame):
        read_back = getattr(self.r, "visible_back_control", None)
        if (read_back is None or self.journal["pending"] is not None or self.maintenance.pending is not None
                or not self.is_current_frame(frame)):
            return None
        point = read_back(frame)
        if point is None:
            return None
        visited = [self.r.recovery_header(frame)]
        with self.watch_screen("recover with verified Back", 7,
                               failed_evidence=("navigation-refused", {})):
            for _ in range(12):
                self.tap(point, verified_frame=frame)
                settled = None

                def progressed(current):
                    nonlocal settled
                    if self.r.army_order_footer_visible(current):
                        return False
                    scene = self.search_scene(current)
                    if scene in ("map", "search", "armies", "reports", "other search"):
                        settled = (scene, None, None)
                        return True
                    back = read_back(current)
                    if back is None:
                        return False
                    header = self.r.recovery_header(current)
                    if np.count_nonzero(cv2.absdiff(header, visited[-1]) > 20) <= 35:
                        return False
                    settled = (None, back, header)
                    return True

                frame = self.wait_for(progressed, limit=5)
                if not self.is_current_frame(frame) or settled is None:
                    break
                scene, point, header = settled
                if scene is not None:
                    self.observe_scene(frame, scene)
                    return frame
                if any(np.count_nonzero(cv2.absdiff(header, prior) > 20) <= 35 for prior in visited[:-1]):
                    break
                visited.append(header)
                self.watch_phase["deadline"] = self.monotonic() + 7
            self.retain_decision_evidence("navigation-refused", "verified Back did not reach a new usable screen")
        return None

    def to_map(self):
        if getattr(self.r, "navigation_view", None) is not None:
            frame = self.last_im if self.has_fresh_frame() else self.shot()
            try:
                restored = self.recover_native_map(frame)
            except ScreenStalled:
                restored = None
            if restored is not None:
                self.stuck = 0
            return restored
        for n in range(8):
            current = n == 0 and self.frame_current and self.now() - self.last_frame_at <= 1.5
            im = self.last_im if current else self.shot()
            s = self.search_scene(im)
            if s == "map":
                ready = self.leave_known_screen(im)
                if ready is not None and self.search_scene(ready) == "map":
                    self.observe_scene(ready, s)
                    self.stuck = 0
                    return ready
                if ready is not None:
                    continue
                break
            if s in ("search", "other search", "armies", "reports"):
                ready = self.leave_known_screen(im)
                if ready is not None:
                    self.stuck = 0
                    return ready
                break
            else:
                driver = self.maintenance_driver
                resume = getattr(driver, "resume_from_conscript_exit", None)
                if (resume is not None and self.is_current_frame(im)
                        and self.journal["pending"] is None and self.maintenance.pending is None):
                    with self.watch_screen("recover open Conscript draft", 24):
                        restored = resume(im)
                        frame = self.last_im
                        if (restored and frame is not im and self.is_current_frame(frame)
                                and self.search_scene(frame) == "map" and not self.r.army_order_footer_visible(frame)):
                            self.observe_scene(frame, "map")
                            self.stuck = 0
                            return frame
                        if frame is not im:
                            break
                restored = self.recover_with_visible_back(im)
                if restored is not None:
                    if self.search_scene(restored) == "map":
                        self.stuck = 0
                        return restored
                    ready = self.leave_known_screen(restored)
                    if ready is not None:
                        self.stuck = 0
                        return ready
                    break
                break
        self.stuck += 1
        self.retain_decision_evidence("navigation-refused", "no verified route to the map")
        self.log("No verified route from the current screen to the world map")
        self.report("world map recovery unverified")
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
                        self.wait_cancellable(min(30, float(a["wait"])))
                    elif "shot" in a:
                        name = "shot_" + re.sub(r"\W", "", str(a["shot"]))[:30] + ".jpg"
                        cv2.imwrite(P(name), cv2.resize(self.shot(), FRAME, interpolation=cv2.INTER_AREA),
                                    [cv2.IMWRITE_JPEG_QUALITY, 75])
                        out["shots"].append(name)
                    elif "read" in a:
                        out["text"].append([[t, round(fx(x) * FRAME[0]), round(fy(y) * FRAME[1])]
                                            for t, x, y in self.r.read(self.shot())])
            except (ControlChanged, WorkflowRecheck, ScreenStalled):
                raise
            except Exception as e:
                out["error"] = repr(e)
            write_json("results.json", out)
            self.log(f"Commands {out['id']} done" + (f" with an error: {out['error']}" if out["error"] else ""))
            stay, end = bool(data.get("stay")), self.now() + 300
            while stay and self.now() < end:
                self.wait_cancellable(1)
                nxt = self.pending_commands()
                if nxt:
                    data = nxt
                    break
            else:
                stay = False

    # -- finding mobs
    def anchors(self):
        if self.local_home is not None:
            return ["current"]
        a = ["current", "home"]
        if self.cfg["search_from_stationed_armies"]:
            a += ["army1", "army2", "army3"]
        for ring in range(1, int(self.cfg["search_rings"]) + 1):
            a += [f"{s}{ring}" for s in ("east", "west", "north", "south")]
        return a

    def go_anchor(self, a, *, frame=None, owner=None, expected_home=None, allow_neutral_map=False):
        if (a == "home" and owner and expected_home is not None
                and self.journal["pending"] is None and self.maintenance.pending is None
                and getattr(self.r, "navigation_view", None) is not None):
            return self.recover_owned_overworld(
                owner, expected_home, frame=frame, allow_neutral_map=allow_neutral_map) is not None
        im = (frame if frame is not None and self.frame_current and frame is self.last_im
              and self.r.screen(frame) == "map" else self.to_map())
        if im is None:
            return False
        if a.startswith("army"):
            def has_army_card(frame):
                txt = " ".join(t for t, _, _ in self.r.read(frame, 1015, 130, 1365, 330))
                return len(re.findall(r"\d{1,4}[,.]\d{1,4}", txt)) >= 2

            self.tap(ICONS[int(a[4]) - 1])
            return self.wait_for(has_army_card, limit=3) is not None
        selection, coordinates = self.r.map_selection(im)
        if selection != "settlement":
            if self.r.castle_icon(im):
                point = CASTLE
            elif selection in ("neutral", "land") and owner and expected_home and self.r.world_map_menu_visible(im):
                label = self.r.centered_settlement_label(im, owner)
                if label is None:
                    return False
                point = pt(label[0], label[1] + 90)
            else:
                return False
            self.tap(point, verified_frame=im)
            im = self.wait_for(self.selected_settlement, limit=4)
            if im is None:
                return False
            coordinates = self.r.map_selection(im)[1]
        if expected_home is not None and coordinates != expected_home:
            return False
        if a != "home":
            x, y = {"east": (-325, -130), "west": (325, 130), "north": (-325, 130), "south": (325, -130)}[a[:-1]]
            for _ in range(2 * int(a[-1])):
                self.map_pans += 1
                self.swipe(pt(800 - x, 430 - y), pt(800 + x, 430 + y))
                self.wait(1.2)
        return True

    def selected_settlement(self, frame):
        return self.r.screen(frame) == "map" and self.r.map_selection(frame)[0] == "settlement"

    def open_search_panel(self, frame=None):
        exact_mobs = getattr(self.r, "mobs_chooser_visible", None)

        def mob_tab(im):
            return ((exact_mobs is not None and exact_mobs(im))
                    or self.r.find_text(im, r"^Mobs$", (70, 23, 315, 200)) is not None)

        def finder(im):
            return mob_tab(im) or self.r.find_text(im, r"^(?:Wood|Stone|Ore|Grain)$", (70, 23, 315, 590))

        # The Search chooser can outlive an interrupted navigation attempt.
        chooser_open = (exact_mobs is not None and self.is_current_frame(frame) and self.has_fresh_frame()
                        and exact_mobs(frame) and not self.r.army_order_footer_visible(frame))
        im = frame
        if not chooser_open:
            self.tap(SEARCH, verified_frame=frame)
            im = self.wait_for(finder, limit=3)
            if im is None:
                return None
            self.mark_workflow_progress(("native Search chooser",))
        if not mob_tab(im):
            self.tap(MOB_TAB, verified_frame=im)
            im = self.wait_for(mob_tab, limit=3)
            if im is None:
                return None
        self.mark_workflow_progress(("native Mobs tab",))
        # Opening Search can also restore the complete native Mobs panel directly.
        if getattr(self.r, "mobs_caption_visible", None) and self.r.mobs_caption_visible(im):
            if not self.r.mob_search_panel_ready(im):
                im = self.wait_for(self.r.mob_search_panel_ready, limit=3)
            if im is not None:
                self.observe_scene(im, "search")
            return im
        self.tap(MOBS, verified_frame=im)
        return self.wait_for_screen("search")

    def open_search(self, requested=None, *, frame=None, expected_origin=None):
        im = self.open_search_panel(frame)
        if im is None:
            return None
        if expected_origin is not None and self.r.panel(im)[1] != expected_origin:
            return None
        return self.set_search_level(im, requested)

    def open_local_search(self, level, *, home, owner, known_land=(), reanchor=False):
        """Admit a visible local search without using its origin as a settlement identity."""
        self.local_search_issue = None
        frame = self.last_im if self.frame_current else self.shot()
        scene = self.search_scene(frame)
        if scene not in ("map", "search", "reports") and getattr(self.r, "navigation_view", None):
            frame = self.recover_native_map(frame, preserve_search=True)
            if frame is None:
                self.local_search_issue = f"local search startup could not recover a verified sweep screen ({scene})"
                return None
            scene = self.search_scene(frame)
        if scene == "reports":
            battle = self.r.battle_detail(frame)
            if (battle is None or not self.is_current_frame(frame) or not any(
                    receipt["binding"] == self.binding and self.report_identity(receipt) == self.report_identity(battle)
                    for receipt in self.journal["receipts"])):
                self.local_search_issue = "local search startup could not match the open battle report"
                return None
            self.tap(BACK, verified_frame=frame)
            frame = self.wait_for_search_surface()
            if not self.is_current_frame(frame):
                self.local_search_issue = "local search startup could not verify the screen after leaving the battle report"
                return None
            scene = self.search_scene(frame)
        if scene == "map":
            if self.r.army_order_footer_visible(frame):
                self.local_search_issue = "local search startup still shows the army order panel"
                return None
            selection, coordinates = self.r.map_selection(frame)
            approved_map = ((selection == "settlement" and coordinates == home)
                            or (selection == "land" and coordinates in known_land)
                            or (selection == "neutral" and (self.r.world_map_menu_visible(frame)
                                                           or self.r.centered_settlement_owner(frame, owner))))
            if not approved_map:
                self.local_search_issue = f"local search startup could not verify map navigation ({selection})"
                return None
            # Opening native Search does not authorize targets. Its fresh level and origin below do.
            frame = self.open_search_panel(frame)
        elif scene != "search":
            self.local_search_issue = f"local search startup could not verify the world map or Mobs panel ({scene})"
            return None
        if not self.is_current_frame(frame):
            self.local_search_issue = "local search startup could not verify a fresh Mobs panel"
            return None
        panel = self.r.panel(frame)
        actual_level, origin, _, _ = panel
        radius = self.plan.get("local_search_radius", 0)
        def in_scope(point):
            return point is not None and (point[0] - home[0]) ** 2 + (point[1] - home[1]) ** 2 <= radius ** 2

        if self.accept_fort_sweep_panel(frame):
            self.home_coordinates = home
            return panel
        if reanchor and actual_level is not None and origin is not None and not in_scope(origin):
            self.log(f"Native Mobs search is at {origin}; returning to the configured settlement at {home}")
            with self.watch_screen("reanchor out-of-scope local search", 16, independent=True):
                if not self.go_anchor("home", frame=frame, owner=owner, expected_home=home, allow_neutral_map=True):
                    self.local_search_issue = "local search startup could not verify the settlement after leaving a distant scope"
                    return None
                self.mark_workflow_progress(("native home navigation", home))
                frame = self.open_search_panel(self.last_im)
                if not self.is_current_frame(frame):
                    self.local_search_issue = "local search startup could not verify a fresh Mobs panel at the settlement"
                    return None
                panel = self.r.panel(frame)
                actual_level, origin, _, _ = panel
        minimum = min((rule["min_level"] for rule in self.rules()), default=level)
        if actual_level is None or not minimum <= actual_level <= level or not in_scope(origin):
            self.local_search_issue = (f"native search shows level {actual_level} at {origin}; "
                                       f"expected levels {minimum}–{level} within {radius} map units of {home}")
            return None
        if self.home_coordinates != home:
            self.home_coordinates = home
            self.anchor, self.top_seen = None, 0
            self.restore_search()
        return panel

    def set_search_level(self, im, requested):
        level, origin, _, _ = self.r.panel(im)
        if requested is None:
            self.swipe(SL_LEFT, SL_RIGHT)
        elif level is not None and level < requested:
            ceiling = getattr(self.r, "search_slider_at_ceiling", None)
            if origin is not None and ceiling is not None and self.is_current_frame(im) and ceiling(im):
                return level
            # The client remembers the last level. Restore it only if necessary.
            self.tap(PLUS)
            adjusted = self.wait_for(lambda frame: self.is_search_screen(frame)
                                     and self.r.panel(frame)[0] not in (None, level), limit=2.5)
            if adjusted is None:
                frame = self.last_im
                if (origin is not None and self.is_current_frame(frame) and self.is_search_screen(frame)
                        and self.r.panel(frame)[:2] == (level, origin)):
                    return level
                return None
            adjusted_level = self.r.panel(adjusted)[0]
            if adjusted_level >= requested:
                return adjusted_level
            self.swipe(SL_LEFT, SL_RIGHT)
        elif level is not None:
            return level
        adjusted = self.wait_for(lambda frame: self.is_search_screen(frame) and self.r.panel(frame)[0] is not None)
        return self.r.panel(adjusted)[0] if adjusted is not None else None

    def open_home_search(self, upper_bound, *, expected_home=None):
        """Open native mob search and verify the origin against an owned or known home."""
        self.home_search_issue = None
        known_home = expected_home if expected_home is not None else self.home_coordinates
        frame = self.last_im if self.frame_current else self.shot()
        scene = self.search_scene(frame)
        if scene == "search" and known_home is not None:
            _, origin, _, _ = self.r.panel(frame)
            if origin != known_home:
                return self.unverified_home("open mob search does not show the expected home and a readable level")
            level = self.set_search_level(frame, upper_bound)
            if level is None or self.r.panel(self.last_im)[1] != known_home:
                return self.unverified_home("open mob search could not verify the level at the expected home")
        else:
            if scene in ("armies", "reports"):
                frame = self.leave_known_screen(frame)
                scene = self.search_scene(frame) if frame is not None else None
            if scene != "map":
                return self.unverified_home("world map could not be verified")
            selection, coordinates = self.r.map_selection(frame)
            if selection != "settlement" and self.r.castle_icon(frame):
                if not self.go_anchor("home", frame=frame):
                    return self.unverified_home("home shortcut did not reveal an owned settlement")
                frame = self.last_im
                selection, coordinates = self.r.map_selection(frame)
            if selection == "settlement":
                if coordinates is None or (expected_home is not None and coordinates != expected_home):
                    return self.unverified_home("selected settlement did not match the requested home")
                known_home = coordinates
            elif selection not in ("neutral", "land", "mob") or known_home is None:
                return self.unverified_home(f"home position could not be verified from the {selection} map state")
            level = self.open_search(upper_bound, frame=frame)
            if level is None:
                return self.unverified_home("mob search panel or level could not be verified")
            _, origin, _, _ = self.r.panel(self.last_im)
            if origin != known_home:
                return self.unverified_home(f"mob search origin {origin} does not match expected home {known_home}")
        if origin != self.home_coordinates:
            self.home_coordinates = origin
            self.anchor, self.top_seen = None, 0
            self.restore_search()
        return level

    def unverified_home(self, reason):
        self.home_search_issue = reason
        self.log(f"Home search stopped. {reason}.")
        return None

    def probe(self, a, top):
        """Search once at a verified upper bound. No smaller query can add results."""
        self.search_result = None
        self.search_probe_reason = "search scope or result unreadable"
        self.search_probe_empty = False
        reanchored = False
        if a == "current":
            frame = self.last_im if self.frame_current else self.shot()
            scene = self.search_scene(frame)
            if scene == "search":
                lv, origin, index, count = self.r.panel(frame)
                if self.local_scope_allows(origin) and lv is not None:
                    self.fort_map_base = None
                    if index and count and self.low <= lv <= top:
                        self.search_result = (lv, origin, index, count)
                        return lv, count
                    if lv < top:
                        self.set_search_level(frame, top)
                        current = self.last_im
                        if not self.is_current_frame(current) or self.search_scene(current) != "search":
                            return None
                        lv, adjusted_origin, _, _ = self.r.panel(current)
                        if lv is None or lv < self.low or adjusted_origin != origin:
                            self.search_probe_reason = "search level or origin could not be verified after raising the level"
                            return None
            else:
                surface = frame if scene == "map" else self.leave_known_screen(frame)
                if surface is None and getattr(self.r, "navigation_view", None) is not None:
                    surface = self.recover_native_map(self.last_im)
                if surface is None:
                    return None
                if (self.sweep_fort_base is None and self.fort_map_base is not None
                        and not self.local_scope_allows(self.fort_map_base)):
                    if not self.go_anchor("home", frame=surface, owner=self.local_owner,
                                          expected_home=self.local_home, allow_neutral_map=True):
                        self.search_probe_reason = "could not verify settlement after leaving an owned fort"
                        return None
                    self.mark_workflow_progress(("native home navigation", self.local_home))
                    surface = self.last_im
                    reanchored = True
                lv = (self.open_search(top, frame=surface, expected_origin=self.sweep_fort_origin)
                      if self.sweep_fort_base is not None else self.open_search(top, frame=surface))
        elif a == "home":
            lv = self.open_home_search(top)
        else:
            if not self.go_anchor(a):
                return None
            lv = self.open_search(top)
        if lv is None or lv < self.low:
            self.search_probe_reason = (self.home_search_issue if a == "home" and self.home_search_issue
                                        else "search upper bound could not be set within the plan")
            return None
        _, origin, _, _ = self.r.panel(self.last_im)
        if self.sweep_fort_base is not None and origin != self.sweep_fort_origin:
            self.search_probe_reason = f"native search did not confirm the stationed fort at {self.sweep_fort_base}"
            return None
        if (not reanchored and self.local_home is not None and origin is not None
                and not self.local_scope_allows(origin)):
            self.log(f"Search origin {origin} is outside the local radius; returning to verified home {self.local_home}")
            frame = self.leave_known_screen(self.last_im)
            if frame is None or not self.go_anchor("home", frame=frame, owner=self.local_owner,
                                                   expected_home=self.local_home, allow_neutral_map=True):
                self.search_probe_reason = "could not return to the verified settlement from an out-of-range search"
                return None
            self.mark_workflow_progress(("native home navigation", self.local_home))
            lv = self.open_search(top, frame=self.last_im)
            if lv is None:
                self.search_probe_reason = "could not open native search at the verified settlement"
                return None
            _, origin, _, _ = self.r.panel(self.last_im)
            reanchored = True
        if reanchored:
            if not self.local_scope_allows(origin):
                self.search_probe_reason = f"native search origin {origin} remains outside the settlement radius"
                return None
            self.fort_map_base = None
        if self.same_scope_was_empty(origin, min(lv, top), retry_seconds=SEARCH_RETRY_SECONDS):
            return None
        while lv is not None and lv > top:
            lv = self.step_down(lv)
        if lv is None or lv < self.low:
            self.search_probe_reason = "search upper bound could not be set within the plan"
            return None
        before = self.r.panel(self.last_im)
        level, origin, _, _ = before
        if (level != lv or not self.local_scope_allows(origin)
                or self.same_scope_was_empty(origin, level, retry_seconds=SEARCH_RETRY_SECONDS)):
            return None
        result = self.search_once(before)
        if result is None:
            return None
        actual, start, index, count = self.r.panel(result)
        if count:
            self.search_result = (actual, start, index, count)
            return actual, count
        self.empty_search_scopes[(origin, level)] = self.now()
        self.search_probe_reason = f"no mobs at or below level {level}"
        self.search_probe_empty = True
        if len(self.empty_search_scopes) > 128:
            del self.empty_search_scopes[min(self.empty_search_scopes, key=self.empty_search_scopes.get)]
        return None

    def same_scope_was_empty(self, origin, upper_bound, *, retry_seconds=None):
        timeout = self.cfg["empty_spot_retry_minutes"] * 60 if retry_seconds is None else retry_seconds
        cutoff = self.now() - timeout
        for (point, bound), seen in self.empty_search_scopes.items():
            if point == origin and bound >= upper_bound and seen > cutoff:
                self.search_probe_reason = f"same search scope verified empty at or below level {bound}"
                self.search_probe_empty = True
                return True
        return False

    def probe_nearby_after_empty(self, upper, *, exhausted_origin=None):
        """Try a distinct nearby Mobs origin after a verified query yields no usable candidates."""
        now = self.now()
        frame = self.last_im
        if (self.local_home is None or self.sweep_fort_base is not None
                or now < self.next_local_empty_recovery or not self.is_current_frame(frame)):
            return None
        if exhausted_origin is not None and self.search_scene(frame) == "map":
            if self.open_search(upper, frame=frame) is None:
                return None
            frame = self.last_im
        if self.search_scene(frame) != "search":
            return None
        _, origin, _, _ = self.r.panel(frame)
        if not self.local_scope_allows(origin):
            return None
        if exhausted_origin is not None and origin != exhausted_origin:
            if not self.same_scope_was_empty(origin, upper):
                self.log(f"Search results used; trying native scope now centered at {origin}")
                return self.probe("current", upper)
        cutoff = now - self.cfg["empty_spot_retry_minutes"] * 60
        self.local_search_pans = {key: seen for key, seen in self.local_search_pans.items() if seen > cutoff}
        direction = next((i for i in range(len(LOCAL_SEARCH_PANS)) if (origin, i) not in self.local_search_pans), None)
        if direction is None:
            return None
        frame = self.leave_known_screen(frame)
        if not self.is_current_frame(frame) or self.r.army_order_footer_visible(frame):
            return None
        land = self.r.centered_land_details(frame)
        if land is not None and None in land:
            compact = getattr(self.r, "compact_land_selection", lambda _: False)
            compact_seen = land == (None, None) and compact(frame)

            def settled_land(image):
                nonlocal compact_seen, land
                if (self.search_scene(image) != "map" or self.r.army_order_footer_visible(image)
                        or not self.r.world_map_menu_visible(image)):
                    return False
                land = self.r.centered_land_details(image)
                if land is None:
                    return self.r.map_selection(image)[0] == "neutral"
                if None not in land:
                    return True
                compact_now = land == (None, None) and compact(image)
                if compact_seen and compact_now:
                    land = None
                    return True
                compact_seen = compact_now
                return False

            frame = self.wait_for(settled_land, limit=4)
            if frame is None:
                return None
        if land is not None:
            coordinates, close = land
            if close is None or not self.local_scope_allows(coordinates):
                return None
            self.tap(pt(*close), verified_frame=frame)
            frame = self.wait_for(lambda image: self.search_scene(image) == "map"
                                  and self.r.world_map_menu_visible(image)
                                  and self.r.centered_land_details(image) is None, limit=4)
            if frame is None:
                return None
        start, end = LOCAL_SEARCH_PANS[direction]
        self.input(self.d.swipe, start, end, 300, verified_frame=frame)
        self.local_search_pans[origin, direction] = now
        self.next_local_empty_recovery = now + 1
        self.map_pans += 1
        frame = self.wait_for_search_surface()
        if frame is None or self.open_search(upper, frame=frame) is None:
            return None
        _, nearby, _, _ = self.r.panel(self.last_im)
        if nearby == origin or not self.local_scope_allows(nearby):
            self.log(f"Empty-search recovery stopped: nearby origin {nearby} was unchanged or outside the local radius")
            return None
        self.log(f"Empty-search recovery: trying nearby verified origin {nearby}")
        return self.probe("current", upper)

    def set_sweep_fort_base(self, base, origin=None):
        origin = base if origin is None else origin
        if (self.sweep_fort_base, self.sweep_fort_origin) != (base, origin):
            self.sweep_fort_base, self.sweep_fort_origin = base, origin
            self.anchor, self.top_seen, self.workflow_search_result = None, 0, None

    def ready_fort_sweep_bases(self, *, include_deferred=False):
        settings = self.plan.get("forts", {})
        if self.local_home is None or not settings.get("enabled"):
            return []
        reserved = self.commander_reservations()
        excluded = set(configured_coordinates(settings.get("excluded", []), "forts.excluded"))
        preferred = configured_coordinates(settings.get("preferred", []), "forts.preferred")
        bases = {tuple(order["destination"]) for name, order in self.fort_transfers.stations().items()
                 if not roster_status(self.plan, reserved, name)
                 and not occupied(self.journal["marches"], commander=name)
                 and tuple(order["destination"]) not in excluded
                 and (include_deferred or self.monotonic() >= self.fort_search_retry.get(tuple(order["destination"]), 0))}
        return [base for base in preferred if base in bases] + sorted(bases - set(preferred))

    def accept_fort_sweep_panel(self, frame, *, bases=None, focused_base=None):
        """Bind a native search camera origin to an independently verified garrison."""
        if (not self.is_current_frame(frame) or not self.has_fresh_frame()
                or self.search_scene(frame) != "search" or self.r.army_order_footer_visible(frame)):
            return False
        level, origin, _, _ = self.r.panel(frame)
        if level is None or origin is None:
            return False
        bases = self.ready_fort_sweep_bases() if bases is None else bases
        base = origin
        if focused_base is not None and focused_base in bases:
            # Focusing the exact owned card can center the native search one tile
            # away on either axis. This is a camera origin, never a march source.
            if any(abs(axis - focus) > 1 for axis, focus in zip(origin, focused_base)):
                return False
            base = focused_base
        elif self.sweep_fort_base in bases and self.sweep_fort_origin == origin:
            base = self.sweep_fort_base
        if base not in bases:
            return False
        if (self.sweep_fort_base, self.sweep_fort_origin) != (base, origin):
            self.annotate_decision_frame(frame, "stationed_fort_search", base=base, origin=origin, level=level)
        self.set_sweep_fort_base(base, origin)
        return True

    def open_stationed_fort_search(self, base, upper, frame):
        """Use the existing owned-land navigation once to reach a known garrison."""
        page = self.open_owned_fort_list(frame)
        if not self.is_current_frame(page):
            return False
        surface = self.focus_owned_fort(page, base)
        if not self.is_current_frame(surface):
            return False
        focused_base = base if self.fort_map_base == base else None
        panel = self.open_search_panel(surface)
        if not self.accept_fort_sweep_panel(panel, bases=(base,), focused_base=focused_base):
            return False
        if self.set_search_level(panel, upper) is None or not self.is_current_frame(self.last_im):
            return False
        return self.local_scope_allows(self.r.panel(self.last_im)[1])

    def choose_sweep_base(self, upper):
        bases = self.ready_fort_sweep_bases()
        if bases:
            frame = self.last_im if self.has_fresh_frame() else self.shot()
            if self.accept_fort_sweep_panel(frame, bases=bases):
                return
            if self.maintenance.pending is None:
                base = bases[0]
                try:
                    with self.watch_screen("resume stationed fort search", 18):
                        if self.open_stationed_fort_search(base, upper, frame):
                            return
                except ScreenStalled as error:
                    self.log(str(error))
                self.fort_search_retry[base] = self.monotonic() + SEARCH_RETRY_SECONDS
                self.log(f"Fort {base}: exact native search could not be opened; trying other bases")
        self.set_sweep_fort_base(None)

    def sweep_order_matches_base(self, order, settlement):
        if order["binding"] != self.binding:
            return False
        station_id = order.get("fort_station_id")
        if station_id is None:
            return order.get("home") == list(settlement)
        if order.get("settlement") != list(settlement):
            return False
        station = self.fort_transfers.station(order["commander"], order_id=station_id)
        return bool(station and order.get("home") == station["destination"]
                    and station["stationed_receipt"]["observed_at"] <= order["attempted_at"])

    def local_scope_allows(self, origin):
        if self.sweep_fort_base is not None:
            return origin == self.sweep_fort_origin
        if origin is None:
            return False
        if self.local_home is None:
            return True
        x, y = self.local_home
        return (origin[0] - x) ** 2 + (origin[1] - y) ** 2 <= self.plan.get("local_search_radius", 0) ** 2

    def search_once(self, before, *, same_count=False):
        """Advance one visible result and wait until the displayed index actually changes."""
        level, origin, index, total = before
        if not level or origin is None or (same_count and (not total or not index)):
            return None
        frame = self.last_im
        if not self.is_current_frame(frame) or self.r.panel(frame) != before:
            return None
        expected = index % total + 1 if index and total else 1
        self.tap(GO, verified_frame=frame)

        def resolved(frame):
            l, anchor, i, n = self.r.panel(frame)
            if (l, anchor) != (level, origin):
                return False
            if n:
                if not i or not 1 <= i <= n:
                    return False
                if same_count and n != total:
                    return True
                return i == expected and (i != index or n != total)
            if i == 0 and n == 0:
                return True
            tokens = sorted(self.r.read(frame, 635, 388, 935, 458), key=lambda token: token[1])
            notice = re.sub(r"\s+", "", "".join(text for text, _, _ in tokens)).casefold()
            return notice == "nosuitablelandtile"

        frame = self.wait_for(resolved, limit=3)
        if self.is_current_frame(frame):
            panel = self.r.panel(frame)
            if panel != before:
                self.mark_workflow_progress(("search result", panel))
        return frame

    def restore_search_index(self, scope):
        level, origin, index, budget = scope
        self.search_cursor_issue = None
        view = self.last_im if self.frame_current else self.shot()
        screen = self.search_scene(view)
        if screen == "other" or (screen == "map" and self.r.army_order_footer_visible(view)):
            view = self.wait_for_search_surface(limit=3)
            if not self.is_current_frame(view):
                return None
            screen = self.search_scene(view)
        if screen != "search":
            if screen != "map":
                return None
            restored = self.open_search(level, frame=view, expected_origin=origin)
            view = self.last_im
            if restored != level:
                if self.frame_current and self.search_scene(view) == "search":
                    self.record_search_cursor_drift(scope, self.r.panel(view))
                return None
        panel = self.r.panel(view)
        if panel[:2] != (level, origin):
            self.record_search_cursor_drift(scope, panel)
            return None
        if panel[3] not in (None, budget):
            return None
        if panel[2] is None:
            view = self.search_once(panel)
            if view is None:
                return None
            panel = self.r.panel(view)
        if panel[3] != budget or not panel[2]:
            return None
        for _ in range((index - panel[2]) % budget):
            view = self.search_once(panel, same_count=True)
            if view is None or (panel := self.r.panel(view))[3] != budget:
                return None
        return panel if panel == scope else None

    def record_search_cursor_drift(self, scope, panel):
        if panel[:2] != scope[:2]:
            self.search_cursor_issue = (f"native search changed from level {scope[0]} at {scope[1]} "
                                        f"to level {panel[0]} at {panel[1]}")

    def search_result_focused(self, frame, scope):
        marker_ready = getattr(self.r, "search_focus_ready", None)
        return (marker_ready is None or marker_ready(frame)) and self.r.panel(frame) == scope

    def open_search_candidate(self, scope):
        level, _, index, count = scope
        frame = self.last_im if self.frame_current else self.shot()
        if not self.search_result_focused(frame, scope):
            frame = self.wait_for(lambda image: self.search_result_focused(image, scope), limit=3)
        if not self.is_current_frame(frame):
            self.log(f"Search skipped result {index}/{count}: matching focus was not verified")
            return None
        if self.visible_march_at_target(frame):
            return INCOMING_MARCH
        tracked = [march for march in self.journal["marches"] if march.get("binding") == self.binding
                   and march.get("report_checked_at") is None]
        names_at_focus = getattr(self.r, "tracked_names_at_search_focus", None)
        if tracked and names_at_focus:
            visible = names_at_focus(frame)
            matches = [tuple(march["coordinates"]) for march in tracked
                       if normalized(march["commander"]) in visible]
            if len(matches) == 1:
                self.log(f"Search skipped result {index}/{count}: a tracked army already reserved {matches[0]}")
                return (None, matches[0], "")
        self.tap(MOB, verified_frame=frame)
        card = None
        active_destinations = {tuple(march["coordinates"]) for march in tracked}
        read_shifted = getattr(self.r, "shifted_mob_coordinates", None)

        def card_ready(image):
            nonlocal card
            card = self.r.card(image)
            if card is not None:
                return 1 <= card[0] <= level
            if active_destinations and read_shifted is not None:
                coordinates = read_shifted(image)
                if coordinates in active_destinations:
                    self.log(f"Search skipped result {index}/{count}: a tracked army already reserved {coordinates}")
                    card = (None, coordinates, "")
                    return True
            return False

        ready = card_ready
        if getattr(self.r, "shared_order_ocr", False):
            ready = self.after_heading_changes(frame, MOB_CARD_HEADING_BOX, card_ready, tolerance=6)
        frame = self.wait_for(ready, limit=3)
        if not self.is_current_frame(frame):
            self.log(f"Search skipped result {index}/{count}: mob card unreadable after one focus tap")
            return None
        return card

    def search_candidates(self, anchor, first, visited, *, exact_origin=None):
        level, origin, start, budget = first
        if not start or not budget or start > budget:
            return "search result count or cursor unreadable"
        observed = first
        seen_results = set()
        unreadable_cards = False
        count_changed = False
        while True:
            level, origin, index, count = observed
            if exact_origin is not None and origin != exact_origin:
                return "native search moved away from the verified fort origin"
            if exact_origin is None and not self.local_scope_allows(origin):
                return "native search moved outside the configured settlement radius"
            scope = (level, origin, count)
            if self.scheduled_work_due():
                return
            if not index or not count or index > count or observed in seen_results:
                return "native search cursor could not be advanced"
            seen_results.add(observed)
            self.search_remaining = count - sum((l, point, total) == scope for l, point, _, total in seen_results)
            candidate = None
            previous = self.search_targets.get(observed)
            if previous and self.now() - previous[1] <= 90 and self.search_target_blocked(previous[0]):
                self.reused_search_skips += 1
            elif self.now() - self.unreadable_search_targets.get(observed, -float("inf")) <= 45:
                unreadable_cards = True
            else:
                with self.watch_screen("search result focus", 15):
                    before_focus = self.previous_input
                    candidate = self.open_search_candidate(observed)
                    if (candidate is None and self.previous_input == before_focus
                            and self.is_current_frame(self.last_im)
                            and self.search_result_focused(self.last_im, observed)):
                        candidate = self.open_search_candidate(observed)
                if candidate is None:
                    unreadable_cards = True
                    if self.previous_input != before_focus:
                        self.unreadable_search_targets[observed] = self.now()
                        self.unreadable_search_targets.move_to_end(observed)
                        if len(self.unreadable_search_targets) > 128:
                            self.unreadable_search_targets.popitem(last=False)
            if candidate is INCOMING_MARCH:
                self.log(f"Search skipped result {index}/{count}: visible march route reaches its tile")
            elif candidate is not None:
                coordinates = candidate[1]
                self.search_targets[observed] = (coordinates, self.now())
                self.search_targets.move_to_end(observed)
                if len(self.search_targets) > 128:
                    self.search_targets.popitem(last=False)
                blocked = self.search_target_blocked(coordinates)
                fresh = coordinates not in visited
                visited.add(coordinates)
                if not fresh:
                    self.reused_search_skips += 1
                if (fresh and not blocked and candidate[0] is not None and self.low <= candidate[0] <= level):
                    self.anchor = anchor
                    yield candidate
            if self.scheduled_work_due():
                return
            if not self.search_remaining:
                return "one or more search results could not be verified" if unreadable_cards else None
            with self.watch_screen("next search result", 18):
                observed = self.restore_search_index((level, origin, index % count + 1, count))
                if observed is None:
                    if self.search_cursor_issue:
                        return self.search_cursor_issue
                    # A changed count in the same verified scope can still provide an exact result.
                    frame = self.last_im if self.frame_current else self.shot()
                    if self.search_scene(frame) != "search":
                        return "next native search result could not be verified"
                    panel = self.r.panel(frame)
                    if panel[:2] != (level, origin):
                        self.record_search_cursor_drift((level, origin, index, count), panel)
                        return self.search_cursor_issue
                    if panel[3] in (None, count):
                        return "next native search result could not be verified"
                    if count_changed:
                        return "native search count changed again before the list was exhausted"
                    count_changed = True
                    frame = self.search_once(panel) if not panel[2] else frame
                    observed = self.r.panel(frame) if frame is not None else None
            if observed is None:
                return "next native search result could not be verified"

    def unresolved_dispatch_target(self, coordinates):
        return any(entry.get("dispatch_unverified") and entry.get("binding") == self.binding
                   and tuple(entry["coordinates"]) == tuple(coordinates)
                   for session in self.journal["sessions"].values()
                   for entry in session.get("unverified_battles", ()))

    def search_target_blocked(self, coordinates):
        pending = self.journal["pending"]
        if (occupied(self.journal["marches"], coordinates=coordinates)
                or pending and tuple(pending["coordinates"]) == coordinates
                or self.unresolved_dispatch_target(coordinates)):
            self.occupied_search_skips += 1
            return True
        return self.now() <= self.used.get(coordinates, 0)

    def visible_march_at_target(self, frame):
        route_reader = getattr(self.r, "visible_route_at", None)
        if route_reader is not None and route_reader(frame, MOB):
            self.visible_march_skips += 1
            return True
        return False

    def observe_fighting_armies(self, frame, rows):
        read_timer = getattr(self.r, "army_fight_seconds", None)
        if read_timer is None or not self.is_current_frame(frame):
            return
        now = self.now()
        marches = self.journal["marches"]
        by_name = {normalized(row["name"]): row for row in rows}
        changed = False
        updated = []
        for order in marches:
            busy_until = order.get("engaged_until", 0)
            eta = order.get("eta_at")
            row = by_name.get(normalized(order["commander"]))
            if (row is not None and order["binding"] == self.binding
                    and order.get("session_id") == self.plan.get("session_id")
                    and order.get("report_checked_at") is None and eta is not None
                    and eta <= now and busy_until <= now <= max(eta, busy_until) + 300
                    and (seconds := read_timer(frame, row)) is not None):
                order = self.record_next_battle_round(order, now, seconds)
                changed = True
            updated.append(order)
        if changed:
            self.save_journal(self.journal["pending"], self.journal["receipts"], marches=updated)

    def record_next_battle_round(self, order, observed_at, seconds):
        key = order["attempted_at"]
        self.early_return_focus.discard(key)
        self.focused_return_orders.discard(key)
        self.completion_polls.pop(key, None)
        self.march_rail_due.pop(key, None)
        self.log(f"{order['commander']} still fighting at {tuple(order['coordinates'])}; next round in {seconds}s")
        return {**order, "engaged_until": observed_at + seconds, "engaged_observed_at": observed_at}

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
        top, tried = allowed_max, set()
        examined_scopes = set()
        tried_lower_scope = False
        compare_limit = max(1, int(self.cfg["spots_to_compare"]))
        spots = (["current"] if self.sweep_fort_base is not None else
                 [a for a in self.anchors() if self.now() - self.empty.get((a, "all"), -1e9) > retry])
        spots.sort(key=lambda a: (a != "current", a != self.anchor))
        best, looked = None, 0
        queue = [(anchor, top) for anchor in spots]
        resumed, self.workflow_search_result = self.workflow_search_result, None
        if (resumed is not None and self.has_fresh_frame() and self.r.panel(self.last_im) == resumed
                and self.local_scope_allows(resumed[1]) and self.low <= resumed[0] <= top):
            issue = yield from self.search_candidates("current", resumed, tried)
            if not issue or self.scheduled_work_due():
                return
            self.search_issue = issue
        while queue or best:
            if self.scheduled_work_due() or self.cap_reason():
                return
            if best and (not queue or looked >= compare_limit):
                a, lv = best[2], best[0]
                with self.watch_screen("mob search", 27):
                    got = self.probe(a, lv)
                best, looked = None, 0
                if got is None:
                    self.record_search_probe_failure()
                    continue
            else:
                a, upper = queue.pop(0)
                with self.watch_screen("mob search", 27):
                    got = self.probe(a, upper)
                    if got is None and a == "current" and self.search_probe_empty:
                        self.search_observed_empty = True
                        got = self.probe_nearby_after_empty(upper)
                looked += 1
                if got:
                    self.log(f"{a}: {got[1]} mob(s) at level {got[0]}")
                    if best is None or (got[0], got[1]) > best[:2]:
                        best = (got[0], got[1], a)
                    if (a != "current" and compare_limit > 1
                            and not (got[0] >= self.top_seen and best[2] == a)):
                        continue                 # compare with another spot first
                    best = None
                else:
                    self.record_search_probe_failure()
                    self.log(f"{a}: {self.search_probe_reason}")
                    continue
            lv, n = got
            self.search_observed_results = True
            self.top_seen = max(self.top_seen, lv)
            result = self.search_result
            searched_nearby = False
            while result is not None:
                examined_scopes.add(result[:2])
                issue = yield from self.search_candidates(a, result, tried)
                if issue:
                    self.search_issue = issue
                    frame = self.last_im
                    if (self.search_cursor_issue and self.local_home is not None
                            and self.is_current_frame(frame) and self.search_scene(frame) == "search"):
                        level, origin, _, _ = self.r.panel(frame)
                        if (level is not None and self.low <= level <= top and self.local_scope_allows(origin)
                                and (level, origin) not in examined_scopes):
                            upper = top
                            rejected = self.search_power_rejected_level
                            if not tried_lower_scope and rejected is not None and self.low < rejected <= level:
                                upper = rejected - 1
                                tried_lower_scope = True
                            self.log(f"{issue}; continuing at {origin} with a search ceiling of {upper}")
                            self.search_issue = f"{issue}; the previous result list was not exhausted"
                            self.search_cursor_issue = None
                            queue.insert(0, ("current", upper))
                            break
                    return
                if (searched_nearby or a != "current" or self.search_remaining != 0 or self.scheduled_work_due()
                        or self.local_home is None or not self.can_inspect_sweeps()):
                    break
                with self.watch_screen("search next eligible scope", 27):
                    nearby = self.probe_nearby_after_empty(top, exhausted_origin=result[1])
                result = self.search_result if nearby else None
                if result is None or result[:2] in examined_scopes:
                    break
                searched_nearby = True
                self.log(f"Search continued to {result[3]} result(s) from {result[1]}")

    def record_search_probe_failure(self):
        if self.search_probe_empty:
            self.search_observed_empty = True
        elif self.search_probe_reason:
            self.search_issue = self.search_probe_reason

    # -- sending
    def concurrency(self):
        return 1 if self.once else self.plan.get("selection", {}).get("max_concurrent", 1)

    def rules(self):
        return configured_sweep_rules(self.plan)

    def session(self):
        session = self.journal["sessions"].get(self.plan.get("session_id"), {})
        if session and session["binding"] != self.binding:
            raise ValueError("This session ID belongs to another emulator")
        return session

    def commander_reservations(self):
        session = self.session()
        transfers = [normalized(row["commander"]) for row in self.fort_transfers.orders()
                     if row["session_id"] == self.plan.get("session_id") and row["state"] != "not_invoked"]
        return list(dict.fromkeys([*session.get("attempted_commanders", []), *session.get("refill_reservations", []),
                                   *transfers]))

    def restore_search(self):
        session_id = self.plan.get("session_id")
        home = list(self.home_coordinates) if self.home_coordinates is not None else None
        key = [session_id, self.binding, home]
        if key == self.cache_key:
            return
        self.cache_key = key
        self.empty.clear()
        self.empty_search_scopes.clear()
        self.empty_search_due_at = 0.0
        self.local_search_pans.clear()
        self.next_local_empty_recovery = 0
        self.travel_observations.clear()
        self.search_targets.clear()
        cache = read_object(P("search_cache.json"), {})
        if session_id and home is not None and cache.get("key") == key:
            for anchor, level, seen in cache.get("empty", []):
                if self.now() - seen < self.cfg["empty_spot_retry_minutes"] * 60:
                    self.empty[anchor, level] = seen
            for x, y, level, seen in cache.get("empty_search_scopes", []):
                if self.now() - seen < self.cfg["empty_spot_retry_minutes"] * 60:
                    self.empty_search_scopes[(x, y), level] = seen
            for name, x, y, seconds, seen in cache.get("travel", []):
                if self.now() - seen < 300:
                    self.travel_observations[name, x, y] = seconds, seen

    def save_search(self):
        if not self.plan.get("session_id") or self.home_coordinates is None:
            return
        observed = sorted(self.empty.items(), key=lambda entry: entry[1])[-128:]
        travel = sorted(self.travel_observations.items(), key=lambda entry: entry[1][1])[-128:]
        write_json("search_cache.json", {"key": self.cache_key,
                   "empty": [[anchor, level, seen] for (anchor, level), seen in observed],
                   "empty_search_scopes": [[*origin, level, seen]
                                           for (origin, level), seen in self.empty_search_scopes.items()],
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
        duration = caps.get("max_runtime_minutes")
        if duration is not None and self.now() - session.get("started_at", self.now()) >= duration * 60:
            return "session runtime cap"
        ceiling = caps.get("max_stamina")
        if ceiling is not None:
            stamina = session.get("reserved_stamina", 0) + self.fort_transfers.reserved_stamina(self.plan.get("session_id"))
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
        enforce_power_limits = encounter_mode(self.plan, row["name"]) == LEGACY_DIFFICULTY_MODE
        if not encounter_allowed(self.plan, row["name"], difficulty):
            return "encounter difficulty unreadable or disallowed", None
        power_ratio = safety.get("min_power_percent_of_defender")
        if enforce_power_limits and power_ratio is not None and (type(defender_power) is not int or defender_power <= 0
                                        or type(row["power"]) is not int
                                        or 100 * row["power"] < power_ratio * defender_power):
            return "current army power below the configured defender ratio", None
        loss_counts = self.session().get("totals", metrics())["losses"]
        remaining = None
        if "max_session_losses" in safety and not loss_counts["unreadable_receipts"]:
            reserved = sum(march.get("loss_reservation", 0) for march in self.journal["marches"]
                           if march.get("session_id") == self.plan.get("session_id"))
            remaining = safety["max_session_losses"] - loss_counts["known_total"] - reserved
        history = [battle for battle in self.journal["receipts"] if battle["binding"] == self.binding]
        comparable = comparable_reports(history, row, mob, defender_power)
        reason = historical_gate(safety, comparable, mob, defender_power, remaining,
                                 enforce_power_limit=enforce_power_limits)
        scoring = self.plan.get("scoring")
        if reason or not scoring:
            return reason, None
        score = target_score(scoring, comparable, cost, seconds)
        if score is None or score <= 0:
            return "insufficient profitable reward evidence", None
        return "", score

    def requalifiable_order(self, commander):
        """Find a past reservation that an authoritative current Army view may retire."""
        session_id, home = self.plan.get("session_id"), self.local_home
        if not session_id or home is None or self.journal["pending"] is not None:
            return None
        matches = [march for march in self.journal["marches"] if plain(march["commander"]) == plain(commander)]
        if len(matches) != 1:
            return None
        old = matches[0]
        if old.get("engaged_until", 0) > self.now():
            return None
        original = self.journal["sessions"].get(old.get("session_id"), {})
        eta, travel = old.get("eta_at"), old.get("march_seconds")
        if old.get("session_id") == session_id:
            safety = self.plan.get("safety", {})
            if (old.get("requires_exact_losses") or "max_session_losses" in safety
                    or self.plan.get("caps", {}).get("stop_on_outcomes")):
                return None
        if (old.get("home") != list(home) or old["binding"] != self.binding
                or original.get("binding") != self.binding or type(eta) not in (int, float)
                or type(travel) is not int or travel <= 0 or self.now() <= eta + travel + 30):
            return None
        return old

    def refill_has_active_march(self, commander):
        return (self.fort_transfers.holds(commander) or
                (occupied(self.journal["marches"], commander=commander) and self.requalifiable_order(commander) is None))

    def requalify_expired_refill(self, driver, commander):
        """Release only the old order after the native named army is seen in town."""
        old = self.requalifiable_order(commander)
        if old is None:
            return False
        observe = getattr(driver, "inspect_in_town_army", None)
        proof = observe(commander) if observe else None
        if (not isinstance(proof, dict) or proof.get("panel") not in ("army_in_town", "outfit_reserves")
                or not isinstance(proof.get("commander"), str)
                or normalized(proof["commander"]) != normalized(commander)
                or driver.opened not in ("Army", "Outfit") or not self.has_fresh_frame()):
            return False
        self.action_allowed()
        if self.requalifiable_order(commander) is not old:
            return False
        sessions = deepcopy(self.journal["sessions"])
        history = sessions[old["session_id"]].setdefault("unverified_battles", [])
        history.append({**old, "outcome": None, "losses": None, "requalified_at": self.now(),
                        "own_outfit_observed_at": self.last_frame_at})
        self.save_journal(None, self.journal["receipts"], sessions,
                          [march for march in self.journal["marches"] if march is not old])
        self.log(f"{old['commander']} verified in town; past battle result remains unverified")
        return True

    def can_inspect_sweeps(self):
        if self.journal["pending"] is not None:
            return False
        return bool(available_commands(self.concurrency(), self.journal["marches"], None)) or any(
            self.requalifiable_order(march["commander"])
            and not roster_status(self.plan, self.commander_reservations(), march["commander"])
            for march in self.journal["marches"]
        )

    def check_row(self, row, mob=None):
        """(rule, '') if the plan lets this army sweep this mob now, otherwise (rule or None, why not)."""
        status = roster_status(self.plan, self.commander_reservations(), row["name"])
        if status:
            return None, status
        if self.fort_transfers.holds(row["name"]):
            return None, "commander fort transfer unresolved"
        if mob and not target_commander_allowed(self.plan, mob[2], row["name"]):
            return None, "commander is excluded from this mob type"
        if not self.once and any(normalized(job["commander"]) == normalized(row["name"])
                                 for job in self.plan.get("outfit", ())):
            return None, "legacy outfit requires verified exact refill"
        pending = self.maintenance.pending
        if (pending and pending["kind"] in ("refill", "recall_speedup")
                and plain(pending["commander"]) == plain(row["name"])):
            return None, "commander maintenance result pending"
        if self.requires_troop_composition(row["name"]) and "refill" not in self.maintenance_kinds()[0]:
            return None, "configured troop composition needs a qualified refill adapter"
        old = self.requalifiable_order(row["name"])
        if (occupied(self.journal["marches"], coordinates=mob[1] if mob else None)
                or (old is None and occupied(self.journal["marches"], commander=row["name"]))):
            return None, "commander or target already marching"
        if not self.once and (session := self.plan.get("session_id")):
            self.maintenance.note_army_count(session, self.revision, normalized(row["name"]), row.get("troop_count"))
        rules = self.rules()
        rule = next((r for r in rules if "commander" in r and plain(r["commander"]) == plain(row["name"])), None)
        if rule is None:
            rule = {**rules[-1], "commander": row["name"]}
        elif rule["commander"] == normalized(row["name"]):
            rule = {**rule, "commander": row["name"]}
        c = self.cmd.setdefault(rule["commander"], {"sweeps": 0, "power_at_start": row["power"]})
        c.update({key: row.get(key) for key in ("level", "stamina", "power", "troop_count")},
                 seen=time.strftime("%H:%M:%S"))
        why = ""
        if row["stamina"] is None or row["power"] is None:
            why = "could not read stamina or power"
        elif row["stamina"] < rule["min_stamina"]:
            why = "low stamina"
        if not why and mob:
            why = sweep_target_block(rule, mob[0], mob[2])
        if not why and ("min_troops" in rule or old is not None or self.plan.get("refill", {}).get("enabled")
                        or encounter_mode(self.plan, row["name"]) != LEGACY_DIFFICULTY_MODE):
            if row.get("troop_count") is None:
                why = "current troop count unreadable"
            elif row["troop_count"] < rule.get("min_troops", 1):
                why = "current troop count below the plan minimum"
        if not why and row["power"] < rule["min_power"]:
            why = "army below the plan's minimum power"
        c["waiting_for"] = why
        return rule, why

    def check_sweep_row(self, row, mob):
        """Offer each army only targets from its own verified search base."""
        name = row["name"]
        station = self.fort_transfers.station(name)
        base = tuple(station["destination"]) if station else None
        if self.fort_transfers.holds(name):
            return None, "commander fort transfer unresolved"
        if base != self.sweep_fort_base:
            return None, "commander is stationed at another base" if station else "commander is not stationed at this fort"
        return self.check_row(row, mob)

    def try_send(self, mob):
        """Mob card is open. Returns sent, range (out of reach), busy (nobody free), skip (not for
        whoever is free), far or error."""
        self.badge_before_send = None
        self.march_rail_before_send = None
        if not self.can_inspect_sweeps():
            return "pending"
        if occupied(self.journal["marches"], coordinates=mob[1]):
            return "skip"
        frame = self.last_im if self.frame_current else self.shot()
        actual_card = self.r.card(frame)
        if actual_card != mob:
            self.log(f"Sweep skipped: verified mob card changed or became unreadable (expected {mob[0]} at {mob[1]})")
            return "unreadable"
        if self.visible_march_at_target(frame):
            self.log("Sweep skipped: a visible march route reaches the verified mob tile")
            return "skip"
        self.badge_before_send = None
        badge_reader = getattr(self.r, "report_badge", None)
        if badge_reader and (badge := badge_reader(frame)) is not None:
            self.badge_before_send = (badge, self.now())
        read_rail = getattr(self.r, "march_rail", None)
        if read_rail is not None:
            self.march_rail_before_send = [portrait for _, _, portrait in read_rail(frame) if portrait is not None]
        started = self.monotonic()
        first_capture = self.capture_count
        first_ocr = getattr(self.r, "ocr_calls", 0)
        self.tap(SWEEP, verified_frame=frame)
        im = self.wait_for_screen("armies", after_sweep=frame)
        if im is None:
            self.log("Sweep skipped: Choose Army did not become readable after opening the verified mob")
            return "unreadable"
        legacy_for_all = (encounter_mode(self.plan) == LEGACY_DIFFICULTY_MODE
                          and all(encounter_mode(self.plan, rule["commander"]) == LEGACY_DIFFICULTY_MODE
                                  for rule in self.plan.get("sweep", ())))
        defense_limit = self.plan.get("safety", {}).get("max_defender_power") if legacy_for_all else None
        if (defense_limit is not None and self.is_current_frame(im)
                and self.r.sweep_target(im) == (mob[0], list(mob[1]))):
            defense = self.r.target_power(im)
            if type(defense) is int and defense > defense_limit:
                self.log(f"Sweep skipped at {mob[1]}: defender power {defense:,} exceeds {defense_limit:,}")
                self.leave_army_search(im)
                return "defender over limit"
        best, blocked, unsuited, far, out_of_range = None, 0, 0, 0, 0
        refill_candidates = []
        refill_due = False
        included, _ = selection_lists(self.plan)
        selection = self.plan.get("selection", {})
        auto = selection.get("auto_fill", selection.get("mode") == "auto")
        checked = {normalized(march["commander"]) for march in self.journal["marches"]
                   if self.requalifiable_order(march["commander"]) is None}
        seen_pages = set()
        page = 0
        x, y = mob[1]
        while True:
            rows = self.visible_army_rows(im)
            self.observe_fighting_armies(im, rows)
            signature = tuple((normalized(row["name"]), row.get("troop_count") is not None) for row in rows)
            clipped_counts = set()
            if signature in seen_pages:
                self.log("Army list returned to an already inspected page")
                break
            seen_pages.add(signature)
            def recent_travel(row):
                if self.sweep_fort_base is not None:
                    return float("inf")
                seconds, seen = self.travel_observations.get((normalized(row["name"]), x, y), (float("inf"), 0))
                return seconds if self.now() - seen < 300 else float("inf")

            for row in sorted(rows, key=recent_travel):
                name = normalized(row["name"])
                if name in checked:
                    continue
                # A previous selection can move the list even when its quote never settles.
                row = next((visible_row for visible_row in self.visible_army_rows(im)
                            if normalized(visible_row["name"]) == name), None)
                if row is None:
                    continue
                rule, why = self.check_sweep_row(row, mob)
                if (why == "current troop count unreadable"
                        and row["y"] + TROOP_COUNT_MAX_OFFSET > ARMY_READER_BOTTOM):
                    clipped_counts.add(name)
                    continue
                checked.add(name)
                if rule is None:
                    if name in included or auto:
                        self.cmd.setdefault(row["name"], {"sweeps": 0})["waiting_for"] = why
                    continue
                if why:
                    if self.can_prepare_low_troop_refill(why, row["name"]):
                        refill_candidates.append(row["name"])
                    unsuited += why in ("mob level", "mob type")
                    continue
                if self.refill_due_before_sweep(row["name"]):
                    self.cmd[rule["commander"]]["waiting_for"] = "current army needs its due refill check"
                    refill_candidates.append(row["name"])
                    continue
                travel_limit = rule["max_march_minutes"] * 60
                selected = self.select_order(im, row["name"], mob, travel_limit=travel_limit)
                if selected is None:
                    self.cmd[rule["commander"]]["waiting_for"] = "selected army or march preview unreadable"
                    blocked += 1
                    if not self.frame_current or not self.is_army_screen(self.last_im):
                        return "unreadable"
                    im = self.last_im
                    continue
                im = selected
                if self.order_frame_binding is not None:
                    current_rows = self.highlighted_army_rows(im)
                    if len(current_rows) != 1 or normalized(current_rows[0]["name"]) != name:
                        return "unreadable"
                    row = current_rows[0]
                self.mark_verified_army_progress(name)
                ok, secs, cost = self.r.order(im)
                if not ok or secs is None or cost is None or cost <= 0:
                    if not ok and any("outside" in word.lower() for word, _, _ in self.r.read(im, 470, 500, 1438, 805)):
                        out_of_range += 1
                    else:
                        blocked += 1
                elif row["stamina"] < cost:
                    self.cmd[rule["commander"]]["waiting_for"] = "low stamina"
                elif secs > travel_limit:
                    far += 1
                    self.cmd[rule["commander"]]["waiting_for"] = "march exceeds configured travel time"
                    self.log(f"Sweep skipped for {rule['commander']}: displayed travel {secs}s exceeds {travel_limit}s")
                else:
                    if self.sweep_fort_base is None:
                        self.travel_observations[normalized(row["name"]), x, y] = secs, self.now()
                    power = self.r.target_power(im)
                    if defense_limit is not None and type(power) is int and power > defense_limit:
                        self.log(f"Sweep skipped at {mob[1]}: defender power {power:,} exceeds {defense_limit:,}")
                        self.leave_army_search(im)
                        return "defender over limit"
                    difficulty = self.r.encounter_difficulty(im)
                    why, score = self.matchup(row, mob, power, cost, secs, difficulty)
                    if why:
                        unsuited += 1
                        self.cmd[rule["commander"]]["waiting_for"] = why
                        continue
                    if not self.plan.get("scoring"):
                        result = self.commit_dispatch(im, mob, rule["commander"], secs)
                        if result == "pending" and self.journal["pending"] is not None:
                            self.order_captures.append(self.capture_count - first_capture)
                            self.order_ocr_calls.append(getattr(self.r, "ocr_calls", 0) - first_ocr)
                        if result == "pending":
                            self.army_dwell_ms.append((self.monotonic() - started) * 1000)
                            return result
                        if result == "maintenance":
                            refill_due = True
                            continue
                        self.cmd[rule["commander"]]["waiting_for"] = "exact send check did not pass"
                        blocked += 1
                        if not self.is_current_frame(self.last_im) or not self.is_army_screen(self.last_im):
                            return "unreadable"
                        im = self.last_im
                        continue
                    rank = (score if score is not None else 0, -secs)
                    if best is None or rank > best[3]:
                        best = (row["name"], secs, rule["commander"], rank)
            if best or (included and included <= checked and not auto):
                break
            visible = self.r.armies(im)
            names = {r["name"] for r in visible if self.army_row_band(r["y"]) is not None}
            clipped_top = any(row["y"] - 8 < ARMY_LIST_TOP for row in visible)
            if clipped_counts:
                scroll_up = False
            elif page == 0:
                scroll_up = clipped_top
            if len(names) < 2 and not clipped_top and not clipped_counts:
                break
            moved = (self.scroll_armies(names, up=scroll_up, needed_counts=clipped_counts)
                     if clipped_counts else self.scroll_armies(names, up=scroll_up))
            if moved is None:
                # A scroll may settle without another row, but its final frame supersedes the old page.
                im = self.last_im
                break
            im = moved
            page += 1
        if best is None:
            self.army_dwell_ms.append((self.monotonic() - started) * 1000)
            if refill_due or any(self.qualify_refill(name) == "maintenance" for name in refill_candidates):
                return "maintenance"
            self.leave_army_search(im)
            if blocked:
                return "unreadable"
            return "range" if out_of_range else "far" if far else "skip" if unsuited else "busy"
        name, secs, who, _ = best
        # select it again and confirm the highlighted army is the intended one before sending
        im = self.select_order(im, name, mob)
        if im is None:
            return "error"
        result = self.commit_dispatch(im, mob, who, secs)
        if result in ("skip", "error"):
            self.leave_army_search(im)
        return result

    def scroll_armies(self, previous_names, *, up=False, needed_counts=(), screen_check=None, return_settled_page=False):
        high, low = pt(243, 270), pt(243, 565)
        previous = self.army_list_sample(self.last_im)
        screen_check = screen_check or self.is_army_screen
        self.swipe(high, low, 380) if up else self.swipe(low, high, 380)
        samples = 0

        def settled(frame):
            nonlocal previous, samples
            samples += 1
            sample = self.army_list_sample(frame)
            stationary = float(cv2.absdiff(previous, sample).mean()) <= 3
            previous = sample
            if not stationary or not screen_check(frame):
                return False
            if return_settled_page and samples > 1:
                return True
            rows = self.visible_army_rows(frame)
            return bool({row["name"] for row in rows} - previous_names) or any(
                normalized(row["name"]) in needed_counts and row.get("troop_count") is not None for row in rows
            )

        frame = self.wait_for(settled, limit=3.5)
        if frame is None:
            self.log("Army scroll stopped without a settled new row")
        return frame

    @staticmethod
    def army_list_sample(frame):
        """Sample the roster alone so map animation cannot look like a moving list."""
        h, w = frame.shape[:2]
        roster = frame[round(fy(ARMY_LIST_TOP) * h):round(fy(790) * h),
                       round(fx(36) * w):round(fx(429) * w)]
        return cv2.resize(roster, (96, 144), interpolation=cv2.INTER_AREA)

    @staticmethod
    def army_row_band(y):
        """The name, resource stats, and upper card border must fit inside the roster."""
        top, bottom = y - 8, y + 65
        return (top, bottom) if ARMY_LIST_TOP <= top and bottom <= ARMY_LIST_BOTTOM else None

    def visible_army_rows(self, frame):
        return [row for row in self.r.armies(frame) if self.army_row_band(row["y"]) is not None]

    def highlighted_army_rows(self, frame):
        if not self.is_current_frame(frame):
            return ()
        if self.selected_army_frame is not frame:
            self.selected_army_rows = tuple(row for row in self.visible_army_rows(frame)
                                           if self.highlighted(frame, row["y"]))
            self.selected_army_frame = frame
        return self.selected_army_rows

    @classmethod
    def army_row_point(cls, row):
        """Tap near the name, inside the upper half of the same card."""
        top, _ = cls.army_row_band(row["y"])
        return pt(243, top + 50)

    def tap_army_row(self, frame, commander):
        if not self.is_current_frame(frame):
            return False
        matches = [row for row in self.visible_army_rows(frame) if plain(row["name"]) == plain(commander)]
        if len(matches) != 1:
            return False
        self.tap(self.army_row_point(matches[0]), verified_frame=frame)
        return True

    def is_army_screen(self, frame):
        army_screen = getattr(self.r, "army_screen", None)
        return army_screen(frame) if army_screen else self.r.screen(frame, fast=False) == "armies"

    def quote_disagreements(self, frame, target, stamina, seconds, cost, power, difficulty):
        read_preview = getattr(self.r, "fast_order_preview", None)
        preview = read_preview(frame) if read_preview else None
        if not preview:
            return ()
        exact = {"target": target, "stamina": stamina, "seconds": seconds, "cost": cost,
                 "power": power, "difficulty": difficulty}
        return tuple(field for field, value in exact.items()
                     if preview[field] is not None and value is not None and preview[field] != value)

    def order_device_binding(self):
        device = self.d
        return (device.serial, device.package, device.display, device.capture_id, device.w, device.h,
                device.input_generation)

    def first_order_frame(self, binding, observe):
        from capture_transport import live_screenshot_routes
        from subprocess import TimeoutExpired

        def check_binding():
            self.workflow_checkpoint(fresh_control=True)
            if not self.d.raw_supported or self.order_device_binding() != binding:
                raise ControlChanged("Army selection capture source or input generation changed")

        self.invalidate_capture()
        check_binding()
        start = self.monotonic()
        request, decode = live_screenshot_routes(self.d)["jpeg"]
        try:
            payload = request(1.5)
            received = self.monotonic()
            image = decode(payload)
        except (TimeoutExpired, OSError, cv2.error):
            image = None
        check_binding()
        if image is not None and image.shape == (binding[5], binding[4], 3):
            decoded = self.monotonic()
            self.order_frame_binding = (binding, received)
            frame = self.record_frame(image, start, (received - start) * 1000, (decoded - received) * 1000)
            state = observe(frame, authoritative=True)
            self.observe_event("order_capture", format="jpeg", state=state, input_generation=binding[-1])
            if state == "ready":
                if self.is_current_frame(frame):
                    return frame
                self.observe_event("order_capture", format="jpeg", state="expired", input_generation=binding[-1])
            elif state not in ("unreadable", "identity_unreadable", "pending", "difficulty_unreadable"):
                self.invalidate_capture()
                return None
        else:
            self.observe_event("order_capture", format="jpeg", state="unavailable", input_generation=binding[-1],
                               elapsed_ms=(self.monotonic() - start) * 1000)

        # Raw gets its own full validation. Fields from the first image are never carried forward.
        self.invalidate_capture()
        check_binding()
        frame = self.shot()
        self.order_frame_binding = (binding, self.monotonic())
        check_binding()
        state = observe(frame, authoritative=True)
        self.observe_event("order_capture", format="raw", state=state, input_generation=binding[-1])
        if state != "ready" or not self.is_current_frame(frame):
            self.invalidate_capture()
            return None
        return frame

    def select_order(self, frame, commander, mob, *, travel_limit=None):
        if not self.is_current_frame(frame):
            self.log(f"Army selection stopped for {commander}: preview frame is stale")
            return None
        reason = "army screen unreadable"
        names = []
        level, coordinates, _ = mob
        read_location = getattr(self.r, "sweep_location", None)
        fast_location = getattr(self.r, "fast_sweep_location", None)
        read_locations = getattr(self.r, "sweep_locations", None)
        read_difficulty = getattr(self.r, "difficulty_evidence", None)
        require_difficulty = encounter_mode(self.plan, commander) != "Unrestricted"

        fields = {}

        def classify(im, *, authoritative=False):
            nonlocal reason, names
            if not self.is_army_screen(im):
                reason = "army screen unreadable"
                return "other"
            point = fast_location(im) if fast_location else None
            if point is None and read_location is not None:
                point = read_location(im)
            locations = read_locations(im) if authoritative and read_locations else []
            fields.update(location=point, locations=locations)
            if (point not in (None, tuple(coordinates)) or len(locations) > 1
                    or (locations and locations[0] != tuple(coordinates))):
                reason = "target coordinates changed"
                return "target_changed"
            difficulty = None
            banner_disputed = False
            if authoritative and read_difficulty:
                difficulty, banner_disputed = read_difficulty(im)
                if banner_disputed and require_difficulty:
                    reason = "difficulty readers disagree on the displayed quote"
                    return "difficulty_conflict"
            selected = self.highlighted_army_rows(im)
            names = [plain(row["name"]) for row in selected]
            fields["highlighted"] = selected
            if names != [plain(commander)]:
                reason = "another row highlighted" if len(names) == 1 else "exact highlight unreadable"
                return "wrong" if len(names) == 1 else "unreadable"
            target = self.r.sweep_target(im)
            fields["target"] = target
            if target is None:
                reason = "exact target level or coordinates unreadable"
                return "identity_unreadable"
            if target != (level, list(coordinates)):
                reason = "target level or coordinates changed"
                return "target_changed"
            can_send, seconds, cost = self.r.order(im)
            fields.update(can_send=can_send, seconds=seconds, stamina_cost=cost)
            if seconds is None or cost is None:
                reason = "march timer or stamina quote unreadable"
                return "pending"
            if authoritative:
                row = selected[0]
                if row["stamina"] is None or row["power"] is None:
                    reason = "selected order is still unreadable"
                    return "pending"
                if not can_send or not 0 < cost <= row["stamina"] or row["power"] <= 0:
                    reason = "selected army cannot send the order"
                    return "unavailable"
            if not authoritative and can_send and travel_limit is not None and seconds > travel_limit:
                # The caller skips this exact preview. It cannot reach Send without a complete quote.
                return "too_far"
            if can_send:
                # All fields, including the transient banner, come from this one capture.
                if not authoritative and read_difficulty:
                    difficulty, banner_disputed = read_difficulty(im)
                    if banner_disputed and require_difficulty:
                        reason = "difficulty readers disagree on the displayed quote"
                        return "difficulty_conflict"
                elif not read_difficulty:
                    difficulty = self.r.encounter_difficulty(im)
                banner = self.r.order_banner(im) if difficulty and hasattr(self.r, "order_banner") else None
                banner_disputed |= banner is not None and banner != difficulty
                if banner_disputed and require_difficulty:
                    reason = "difficulty readers disagree on the displayed quote"
                    return "difficulty_conflict"
                power = self.r.target_power(im)
                conflicts = self.quote_disagreements(im, target, selected[0]["stamina"], seconds, cost, power, difficulty)
                if not require_difficulty:
                    banner_disputed |= "difficulty" in conflicts
                    conflicts = tuple(field for field in conflicts if field != "difficulty")
                if banner_disputed:
                    difficulty = None
                fields.update(defender_power=power, difficulty=difficulty, difficulty_disputed=banner_disputed,
                              conflicting_fields=conflicts)
                if conflicts:
                    reason = f"the two preview readers disagree on {', '.join(conflicts)}"
                    self.observe_event("order_conflict", fields=list(conflicts))
                    return "quote_conflict"
                if difficulty is None and require_difficulty:
                    reason = "difficulty banner unreadable on the displayed quote"
                    return "difficulty_unreadable"
                if power is None:
                    reason = "target power unreadable"
                    return "pending"
            return "ready"

        def observe(im, *, authoritative=False):
            fields.clear()
            state = classify(im, authoritative=authoritative)
            self.annotate_decision_frame(im, "order", commander=commander, mob=mob, state=state,
                                         reason=None if state in ("ready", "too_far") else reason, **fields)
            return state

        state = observe(frame)
        resolved_quotes = ("ready", "too_far")
        if state in resolved_quotes:
            return frame
        terminal = ("other", "target_changed", "difficulty_conflict", "quote_conflict")
        forming = ("pending", "difficulty_unreadable")
        if state in terminal:
            self.log(f"Army selection stopped for {commander}: {reason}")
            return None
        previous_highlight = names
        if state not in (*forming, "identity_unreadable"):
            if self.jpeg_first_order:
                binding = self.order_device_binding()
            if not self.tap_army_row(frame, commander):
                self.log(f"Army selection stopped for {commander}: exact visible row could not be matched")
                return None
            if self.jpeg_first_order:
                current = self.first_order_frame((*binding[:-1], binding[-1] + 1), observe)
                if current is None:
                    self.log(f"Army selection stopped for {commander}: {reason}")
                return current
        resolved = "unreadable"
        samples = 0

        def settled(im):
            nonlocal resolved, samples
            resolved = observe(im)
            samples += 1
            return (resolved in (*resolved_quotes, *terminal)
                    or (resolved == "wrong" and names != previous_highlight) or samples >= 2)

        current = self.wait_for(settled, limit=1.5)
        if samples == 1 and resolved in forming:
            # The correct commander and target are visible. Allow one fresh read of the
            # forming quote when capture alone consumed the initial observation window.
            self.action_allowed()
            current = self.shot()
            resolved = observe(current)
        if self.is_current_frame(current) and resolved in resolved_quotes:
            return current
        self.log(f"Army selection stopped for {commander}: {reason}")
        return None

    def commit_dispatch(self, im, mob, commander, preview_seconds):
        older = self.requalifiable_order(commander)
        live_marches = self.journal["marches"]
        remaining_marches = [march for march in live_marches if march is not older]
        if not available_commands(self.concurrency(), remaining_marches, self.journal["pending"]):
            return "pending"
        if not self.is_current_frame(im):
            self.log("Dispatch skipped: preview frame is stale")
            return "error"
        level, coordinates, name = mob
        if self.unresolved_dispatch_target(coordinates):
            self.log("Dispatch skipped: a previous submission at this target remains unverified")
            return "skip"
        if not name.strip() or not self.is_army_screen(im) or self.r.sweep_target(im) != (level, list(coordinates)):
            self.log("Dispatch skipped: exact army screen and target could not be matched")
            return "error"
        selected = self.highlighted_army_rows(im)
        if len(selected) != 1 or plain(selected[0]["name"]) != plain(commander):
            self.log("Dispatch skipped: highlighted commander could not be matched")
            return "error"
        row = selected[0]
        rule, reason = self.check_sweep_row(row, mob)
        if rule is not None and not reason and self.refill_due_before_sweep(commander):
            return self.qualify_refill(commander) or "skip"
        ok, seconds, cost = self.r.order(im)
        defender_power = self.r.target_power(im)
        needs_refill = self.can_prepare_low_troop_refill(reason, commander)
        if (rule is None or (reason and not needs_refill) or not ok or seconds is None or cost is None or cost <= 0
                or not 0 <= seconds <= rule["max_march_minutes"] * 60
                or abs(seconds - preview_seconds) > 30 or row["stamina"] < cost):
            return "error"
        supported_maintenance, _ = self.maintenance_kinds()
        low_units = getattr(self.r, "order_low_units", None)
        if "refill" in supported_maintenance and low_units and low_units(im) is True:
            self.log(f"{commander}: native Unit numbers are low warning; checking refill first")
            return self.qualify_refill(commander) or "skip"
        read_difficulty = getattr(self.r, "difficulty_evidence", None)
        difficulty, conflict = read_difficulty(im) if read_difficulty else (self.r.encounter_difficulty(im), False)
        banner = self.r.order_banner(im) if difficulty and hasattr(self.r, "order_banner") else None
        mode = encounter_mode(self.plan, commander)
        require_difficulty = mode != "Unrestricted"
        banner_disputed = conflict or (banner is not None and banner != difficulty)
        if banner_disputed and require_difficulty:
            self.log("Dispatch skipped: the two difficulty readers disagree")
            return "error"
        if (difficulty is None and require_difficulty) or type(defender_power) is not int or defender_power <= 0:
            self.log("Dispatch skipped: full quote is unreadable")
            return "skip"
        conflicts = self.quote_disagreements(im, (level, list(coordinates)), row["stamina"], seconds, cost,
                                            defender_power, difficulty)
        if not require_difficulty:
            banner_disputed |= "difficulty" in conflicts
            conflicts = tuple(field for field in conflicts if field != "difficulty")
        if banner_disputed:
            difficulty = None
        if conflicts:
            self.log(f"Dispatch skipped: the two preview readers disagree on {', '.join(conflicts)}")
            self.observe_event("order_conflict", fields=list(conflicts))
            return "error"
        reason, _ = self.matchup(row, mob, defender_power, cost, seconds, difficulty)
        if reason:
            return "skip"
        needs_composition = self.requires_troop_composition(commander)
        if "refill" in supported_maintenance and (needs_refill or needs_composition):
            readiness = self.qualify_refill(row["name"])
            if readiness:
                return readiness
            if needs_refill:
                return "skip"
            self.maintenance.invalidate_refill(self.plan["session_id"], self.revision, normalized(row["name"]))
        ready = time.perf_counter_ns()
        if self.observer:
            self.observe_event("readiness", at=self.now(), verified=True, eligible_count=1,
                               valid_until=self.now() + 2)
        self.workflow_checkpoint(fresh_control=True)
        session_id = self.plan.get("session_id")
        sessions = deepcopy(self.journal["sessions"])
        prior_sessions = self.journal["sessions"]
        if older is not None:
            past = sessions[older["session_id"]].setdefault("unverified_battles", [])
            past.append({**older, "outcome": None, "losses": None, "requalified_at": self.now()})
        if session_id:
            session = sessions.setdefault(session_id, {"binding": self.binding, "started_at": self.now(),
                                                       "attempted_commanders": [], "reserved_stamina": 0, "totals": metrics()})
            session["reserved_stamina"] = session.get("reserved_stamina", 0) + cost
            name_key = normalized(row["name"])
            attempted = session.setdefault("attempted_commanders", [])
            if name_key not in attempted:
                attempted.append(name_key)
        badge = self.badge_before_send
        self.badge_before_send = None
        pre_march_portraits = self.march_rail_before_send
        self.march_rail_before_send = None
        station = self.fort_transfers.station(commander)
        return_base = tuple(station["destination"]) if station else self.home_coordinates
        intent = {"binding": self.binding, "plan_revision": self.revision, "plan_id": self.plan.get("plan_id"),
                  "commander": row["name"], "coordinates": list(coordinates), "level": level,
                  "mob": name, "stamina": row["stamina"], "cost": cost, "power": row["power"],
                  "march_seconds": seconds, "attempted_at": self.now(), "session_id": session_id,
                  "commander_level": row.get("level"), "troop_count": row.get("troop_count"),
                  "defender_power": defender_power,
                  "home": list(return_base) if return_base is not None else None,
                  "report_badge_before": badge[0] if badge and self.now() - badge[1] <= 30 else None,
                  "pre_march_portraits": pre_march_portraits,
                  "observation_version": OBSERVATION_VERSION, "difficulty": difficulty,
                  "difficulty_mode": mode,
                  "difficulty_filter_enabled": require_difficulty,
                  "difficulty_status": "disputed" if banner_disputed else "unreadable" if difficulty is None else "read",
                  "requires_exact_losses": "max_session_losses" in self.plan.get("safety", {}),
                  "loss_reservation": self.plan.get("safety", {}).get("max_losses_per_battle", 0)}
        if station:
            intent.update(fort_station_id=station["id"], settlement=list(self.local_home))
        self.save_journal(intent, self.journal["receipts"], sessions, marches=remaining_marches)
        try:
            self.input(self.d.tap, *SEND, ready=ready, mutation=True, verified_frame=im, dispatch_order=intent)
        except InputNotInvoked:
            # The guard raised before the device input, so the reservation can be withdrawn.
            self.save_journal(None, self.journal["receipts"], prior_sessions, marches=live_marches)
            raise
        finally:
            if self.journal["pending"] is intent:
                self.retain_decision_evidence("dispatch-submitted", "dispatch attempted; outcome unverified",
                                              input_id=self.input_awaiting_capture, order=intent)
        # Any device timeout or unfamiliar screen leaves the intent pending.
        if not require_difficulty:
            self.log(f"Difficulty override on for {row['name']} at {coordinates}: "
                     f"army {row['power']:,}, defender {defender_power:,}")
        self.log(f"Dispatch attempted for {commander} at {coordinates}; awaiting battle report")
        return "pending"

    def can_prepare_low_troop_refill(self, reason, commander):
        return (reason == "current troop count below the plan minimum"
                and (self.plan.get("refill", {}).get("enabled") or native_refill_enabled(self.plan, commander))
                and self.maintenance_driver is not None and "refill" in self.maintenance_driver.kinds)

    def refill_due_before_sweep(self, commander):
        """Give a changed army its native refill check without delaying other ready armies."""
        session = self.plan.get("session_id")
        key = normalized(commander)
        if (self.once or not session or self.fort_transfers.station(commander)
                or not native_refill_enabled(self.plan, commander)
                or "refill" not in self.maintenance_kinds()[0]
                or self.maintenance.unresolved_for("refill", key)):
            return False
        entry = self.maintenance.next_check(session, self.revision, "refill", key)
        return (entry.get("reason") in ("refill check required after sweep", "current army troop count changed")
                and entry.get("at", 0) <= self.now())

    def qualify_refill(self, commander):
        """Schedule exact in-town outfit verification for an eligible army."""
        session_id = self.plan.get("session_id")
        if (self.once or not session_id or not self.maintenance_driver or "refill" not in self.maintenance_driver.kinds
                or roster_status(self.plan, self.commander_reservations(), commander)
                or self.fort_transfers.station(commander) or self.refill_has_active_march(commander)):
            return "skip"
        key = normalized(commander)
        entry = self.maintenance.next_check(session_id, self.revision, "refill", key)
        if "full_troops" in entry or entry.get("reason") in ("army composition verified", "maintenance verified"):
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

    def wait_for_screen(self, expected, limit=5, *, after_sweep=None):
        predicate = {"armies": self.is_army_screen, "search": self.is_search_screen}.get(expected)
        if predicate is None:
            predicate = lambda im: self.r.screen(im) == expected
        if expected == "armies" and after_sweep is not None and getattr(self.r, "shared_order_ocr", False):
            predicate = self.after_heading_changes(after_sweep, SWEEP_HEADING_BOX, predicate)
        frame = self.wait_for(predicate, limit)
        if frame is not None:
            self.observe_scene(frame, expected)
        return frame

    @staticmethod
    def after_heading_changes(previous, box, predicate, *, tolerance=0):
        """Skip OCR once when the expected heading still resembles its pre-tap state."""
        if not isinstance(previous, np.ndarray):
            return predicate
        h, w = previous.shape[:2]
        x0, y0, x1, y1 = box
        x, y = slice(round(fx(x0) * w), round(fx(x1) * w)), slice(round(fy(y0) * h), round(fy(y1) * h))
        before = previous[y, x]
        first = True

        def ready(frame):
            nonlocal first
            initial, first = first, False
            if initial and before.size and isinstance(frame, np.ndarray) and frame.shape == previous.shape:
                if cv2.absdiff(frame[y, x], before).mean() <= tolerance:
                    return False
            return predicate(frame)

        return ready

    def is_search_screen(self, frame):
        return self.search_scene(frame) == "search"

    def search_scene(self, frame):
        heading = getattr(self.r, "fixed_screen_heading", None)
        if heading:
            scene = heading(frame)
            if scene is not None:
                return scene
        panel_ready = getattr(self.r, "mob_search_panel_ready", None)
        return "search" if panel_ready and panel_ready(frame) else self.r.screen(frame)

    def wait_for(self, predicate, limit=5):
        started = time.perf_counter_ns()
        attempted = self.monotonic()
        deadline = attempted + limit
        while True:
            self.workflow_checkpoint(fresh_control=True)
            im = self.shot()
            if predicate(im):
                self.workflow_checkpoint()
                self.readiness_ms.append((time.perf_counter_ns() - started) / 1_000_000)
                return im
            now = self.monotonic()
            interval = min(deadline, attempted + 0.025) - now
            if interval > 0:
                self._sleep(interval)
            self.workflow_checkpoint()
            attempted = self.monotonic()
            if attempted >= deadline:
                break
        self.readiness_timeout_ms.append((time.perf_counter_ns() - started) / 1_000_000)
        return None

    @classmethod
    def highlighted(cls, im, y):
        """The chosen row has a bright cream border along its left edge."""
        band = cls.army_row_band(y)
        if band is None:
            return False
        h, w = im.shape[:2]
        c = im[int(fy(y + 20) * h):int(fy(band[1]) * h), max(0, int(fx(44) * w)):int(fx(53) * w)]
        return c.size > 0 and float(c.mean(axis=2).max(axis=1).mean()) > 150

    # -- battle reports
    def check_reports(self, pending=None, *, quick=False, review=False, initial_frame=None, review_pages=1):
        if pending is None:
            pending = self.journal["pending"]
        if pending is None or pending.get("binding") != self.binding:
            return False
        if not review and pending != self.journal["pending"] and pending not in self.journal["marches"]:
            return False
        require_losses = (pending.get("requires_exact_losses", False)
                          or "max_session_losses" in self.plan.get("safety", {}))
        quick = quick and not require_losses
        started = self.monotonic()
        self.quick_report_open_at = None
        current_return = initial_frame is not None and pending.get("report_checked_at") is not None
        with self.watch_screen("battle report", 110 if review_pages > 1 else 14 if quick else 35,
                               reconcile=current_return):
            result = self.find_report(pending, quick=quick, review=review, initial_frame=initial_frame,
                                      require_losses=require_losses, review_pages=review_pages)
        if quick or (initial_frame is not None and not result):
            frame = self.last_im
            needs_exit = self.frame_current and frame is not None and self.r.screen(frame) == "reports"
            if needs_exit:
                self.leave_quick_report()
            if needs_exit or result:
                self.wait_for_screen("map", limit=4)
            self.report_dwell_ms.append((self.monotonic() - started) * 1000)
        return result

    def leave_quick_report(self):
        exit_ready = self.monotonic()
        self.tap(BACK)
        if self.quick_report_open_at is not None:
            self.report_open_to_exit_ms.append((exit_ready - self.quick_report_open_at) * 1000)

    def find_report(self, pending, *, quick=False, review=False, initial_frame=None, require_losses=False,
                    review_pages=1):
        im = initial_frame if self.is_current_frame(initial_frame) else self.shot()
        screen = self.r.screen(im)
        if screen in ("reports", "search", "map", "armies"):
            self.observe_scene(im, screen)
        summary = screen == "reports" and self.r.battle_detail(im) is not None
        if screen != "map" and not summary and self.r.battle_chart(im):
            self.tap(BATTLE_CHART_CLOSE)
            im = self.wait_for_screen("reports")
            screen = "reports" if im is not None else "other"
        if screen in ("search", "other search", "armies"):
            im = self.leave_known_screen(im)
            screen = "map" if im is not None else "other"
        if screen == "map" and not self.r.panel(im)[0]:
            self.tap(REPORTS, verified_frame=im)
            self.report_opens += 1
            opened_at = self.monotonic()

            def report_ready(frame):
                if self.r.notification_visible(frame):
                    return bool(self.report_rows(frame))
                return (self.monotonic() - opened_at >= 2.5 and self.r.screen(frame) == "reports"
                        and bool(self.report_rows(frame)))

            im = self.wait_for(report_ready, limit=4 if quick else 6)
        elif screen != "reports":
            return False
        if im is None:
            return False

        if quick:
            self.quick_report_open_at = self.monotonic()
        seen = set()
        for page in range(review_pages):
            outcome = self.scan_report_page(im, pending, quick, review, require_losses)
            if outcome is not None:
                return outcome
            if page + 1 < review_pages:
                im = self.next_report_page(self.last_im, seen)
                if im is None:
                    break
        return False

    def scan_report_page(self, im, pending, quick, review, require_losses):
        rows = self.report_rows(im)
        if quick:
            rows = sorted(rows, key=lambda row: not self.report_highlighted(im, row[0]))[:2]
        for y, result in rows:
            timeout = 2.5 if quick else 6
            if not self.report_highlighted(im, y):
                previous = self.r.battle_detail(im)
                self.tap(pt(235, y + 24), verified_frame=im)
                im = self.wait_for(lambda frame: self.report_row_ready(frame, y, result, previous), limit=timeout)
                if im is None:
                    return False
            if not self.report_highlighted(im, y):
                continue
            battle = self.r.battle_detail(im)
            if review:
                if (battle and self.report_identity(pending) == self.report_identity(battle)
                        and result == pending["result"]):
                    casualties = self.read_battle_chart(battle)
                    return self.add_casualties(pending, casualties)
            elif self.matches_report(pending, battle):
                # The matched frame stays valid as evidence after leaving the report.
                if quick:
                    self.leave_quick_report()
                rewards, losses = self.r.battle_evidence(im)
                casualties = self.read_battle_chart(battle) if losses is None and not quick else None
                if casualties is not None:
                    losses = casualties["removed_from_army"]
                if require_losses and losses is None:
                    self.log(f"Matched battle for {pending['commander']}; verified casualties still required")
                    return False
                self.action_allowed()
                self.record_receipt(pending, battle, result, rewards, losses, casualties)
                return True
        return None

    def next_report_page(self, im, seen):
        def signature(frame):
            if self.r.screen(frame) != "reports" or len(self.report_rows(frame)) < 2:
                return None
            tokens = self.r.read(frame, 65, 145, 438, 650)
            return tuple(text.strip().casefold() for text, _, _ in sorted(tokens, key=lambda row: row[2]))

        before = signature(im) if self.is_current_frame(im) else None
        if not before or before in seen:
            return None
        seen.add(before)
        self.input(self.d.swipe, pt(320, 574), pt(320, 230), 350, verified_frame=im)
        candidate = None

        def settled(frame):
            nonlocal candidate
            key = signature(frame)
            stable = bool(key and key == candidate and key not in seen)
            candidate = key
            return stable

        return self.wait_for(settled, limit=5)

    def report_row_ready(self, frame, y, result, previous):
        if self.r.screen(frame) != "reports" or not self.report_highlighted(frame, y):
            return False
        if not any(abs(row_y - y) <= 10 and outcome == result for row_y, outcome in self.report_rows(frame)):
            return False
        battle = self.r.battle_detail(frame)
        return battle is not None and battle != previous

    def read_battle_chart(self, battle):
        self.tap(BATTLE_CHART, verified_frame=self.last_im)
        chart = self.wait_for(self.r.battle_chart, limit=6)
        if chart is None:
            return None
        casualties = self.r.battle_chart_losses(chart, battle)
        self.tap(BATTLE_CHART_CLOSE, verified_frame=chart)
        return casualties

    def report_rows(self, im):
        return battle_report_rows(self.r.read(im, 65, 145, 438, 650))

    @staticmethod
    def report_highlighted(im, y):
        h, w = im.shape[:2]
        strip = im[int(fy(y - 10) * h):int(fy(y + 50) * h), int(fx(78) * w):int(fx(87) * w)]
        return strip.size > 0 and float(strip.mean(axis=2).max(axis=1).mean()) > 150

    @staticmethod
    def report_identity(row):
        return plain(row["commander"]), row["level"], row["coordinates"], row["reported_at"]

    def add_casualties(self, receipt, casualties):
        if (not casualties or receipt.get("losses") is not None
                or self.journal["receipts"].count(receipt) != 1):
            return False
        wounded, dead = casualties.get("wounded"), casualties.get("dead")
        if any(type(value) is not int or value < 0 for value in (wounded, dead)):
            return False
        if casualties.get("removed_from_army") != wounded + dead:
            return False
        self.action_allowed()
        updated = {**receipt, "casualties": casualties, "losses": casualties["removed_from_army"],
                   "loss_review_pending": False}
        sessions = deepcopy(self.journal["sessions"])
        session = sessions.get(receipt.get("session_id"))
        if session:
            totals = session["totals"]
            commander = totals["commanders"].get(plain(receipt["commander"]), {})
            for key, count in (("losses", updated["losses"]), ("wounded", casualties["wounded"]), ("dead", casualties["dead"])):
                for aggregate in (totals, commander):
                    entry = aggregate.get(key)
                    if entry and entry["unreadable_receipts"]:
                        entry["unreadable_receipts"] -= 1
                        entry["verified_receipts"] += 1
                        entry["known_total"] += count
        receipts = [updated if current == receipt else current for current in self.journal["receipts"]]
        self.save_journal(self.journal["pending"], receipts, sessions)
        self.note_wounds(updated)
        return True

    def note_wounds(self, receipt):
        session = self.plan.get("session_id")
        if (session and receipt.get("session_id") == session and self.plan.get("apothecary", {}).get("enabled")
                and self.maintenance_driver and "heal" in self.maintenance_driver.kinds):
            self.maintenance.note_wounds(session, self.revision, (receipt.get("casualties") or {}).get("wounded"))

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
                   "rewards": rewards, "losses": losses, "casualties": casualties,
                   "loss_review_pending": losses is None and not self.once}
        receipt.pop("dispatch_unverified", None)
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
        if session_id and session_id == self.plan.get("session_id") and native_refill_enabled(self.plan, pending["commander"]):
            self.maintenance.invalidate_refill(session_id, self.revision, commander)
        self.note_wounds(receipt)
        self.observe_event("progress", verified=True, id=f"battle:{pending['attempted_at']}",
                           reason="matched battle receipt")
        where = tuple(receipt["coordinates"])
        self.sent.append((receipt["reported_at"], receipt["commander"], receipt["level"], where))
        self.used[where] = self.now() + 1800
        self.cmd.setdefault(receipt["commander"], {"sweeps": 0})["sweeps"] += 1
        self.log(f"{result.capitalize()}: {receipt['commander']} against level {receipt['level']} at {where}")
        self.finished_once = self.once

    # -- looking at and outfitting armies
    def open_city_card(self):
        return self.go_anchor("home")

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
            new = [r for r in self.visible_army_rows(self.shot()) if plain(r["name"]) not in seen]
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
                if not self.tap_army_row(self.last_im, r["name"]):
                    continue
                self.wait(2)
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

    def do_outfits(self):
        if self.plan.get("outfit") and self.outfit_notice_revision != self.revision:
            self.log("Legacy outfit jobs were retained but require a verified exact refill adapter")
            self.outfit_notice_revision = self.revision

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
                            and (row.get("plan_revision") == self.revision or native_refill_enabled(self.plan, row["commander"])))
            verified.update(normalized(row["commander"]) for row in session.get("unverified_battles", [])
                            if row.get("own_outfit_observed_at") is not None and native_refill_enabled(self.plan, row["commander"]))
            verified.update(normalized(row["commander"]) for row in self.journal["marches"]
                            if row.get("session_id") == session_id and not row.get("dispatch_unverified")
                            and self.requalifiable_order(row["commander"]) is row)
        stationed = self.fort_transfers.stations()
        available = {name for name in included | verified if name not in stationed
                     and not roster_status(self.plan, reserved, name) and not self.refill_has_active_march(name)}
        return {"named": included & available, "verified_auto": (verified - included) & available, "reserved": reserved}

    def observe_unqualified_recall_offer(self):
        """Collect one real offer when the explicitly enabled adapter needs UI evidence."""
        driver = self.maintenance_driver
        if (self.once or not self.observer or not self.plan.get("recall_speedups", {}).get("enabled")
                or driver is None or "recall_speedup" in driver.kinds or self.maintenance.pending
                or not hasattr(driver, "inspect_recall_offer")):
            return False
        for order in self.current_return_orders().values():
            attempt = order["attempted_at"]
            if attempt in self.recall_offer_checks:
                continue
            self.recall_offer_checks.add(attempt)
            expected = {"origin": order["coordinates"], "destination": order["home"]}
            try:
                with self.watch_screen("observe native return offer", 7):
                    seen = driver.inspect_recall_offer(order["commander"], expected, order.get("shortcut_portrait"))
            except ScreenStalled:
                seen = None
            if seen and seen["panel"] == "return_speedup_offer":
                self.retain_decision_evidence("recall-survey", "native return offer observed before payment",
                                              commander=order["commander"], route=expected)
                self.report("Native return offer captured; no speedup submitted")
                if not driver.restore_after_recall_survey():
                    self.report("Native return offer captured; safe map exit could not be verified")
                    self.finished_once, self.exit_code = True, 1
                return True
            if driver.opened == "return speedup offer" and not driver.restore_after_recall_survey():
                self.report("Return offer timed out; safe map exit could not be verified")
                self.finished_once, self.exit_code = True, 1
                return True
        return False

    def current_return_routes(self, orders=None):
        if orders is None:
            orders = self.current_return_orders()
        return {name: {"origin": order["coordinates"], "destination": order["home"]}
                for name, order in orders.items()}

    def current_return_orders(self):
        """Look for recent completion evidence, then require the adapter to read the live return."""
        now, session = self.now(), self.plan.get("session_id")
        reserved = self.commander_reservations()
        returns = {}
        seen = set()
        outbound = {normalized(march["commander"]) for march in outbound_marches(self.journal["marches"], now)}
        orders = sorted([*self.journal["receipts"], *self.journal["marches"]],
                        key=lambda order: order["attempted_at"], reverse=True)
        for order in orders:
            name = normalized(order["commander"])
            if name in seen or order["binding"] != self.binding:
                continue
            seen.add(name)
            station = self.fort_transfers.station(name)
            if (name in outbound or order.get("session_id") != session
                    or (station is not None and order.get("fort_station_id") != station["id"])
                    or roster_status(self.plan, reserved, name)):
                continue
            returned = order.get("reported_at", order.get("report_checked_at"))
            travel = order.get("march_seconds")
            if (type(returned) not in (int, float) or type(travel) is not int
                    or self.home_coordinates is None or not self.sweep_order_matches_base(order, self.home_coordinates)
                    or self.fort_transfers.holds(name)
                    or not 0 <= now - returned < travel):
                continue
            returns[name] = order
        return returns

    def maintenance_kinds(self):
        heal = self.plan.get("apothecary", {})
        driver = self.maintenance_driver
        native = getattr(driver, "native_refill", False) is True and bool(self.plan.get("session_id"))
        native = native and self.plan.get("refill", {}).get("enabled") is not False
        enabled = {"refill": self.plan.get("refill", {}).get("enabled") or self.plan.get("troops") or native,
                   "training": self.plan.get("training", {}).get("enabled"),
                   "heal": heal.get("enabled"),
                   "owned_speedup": heal.get("enabled") and heal.get("speedups", {}).get("enabled"),
                   "recall_speedup": self.plan.get("recall_speedups", {}).get("enabled"),
                   "levy": self.plan.get("levy", {}).get("enabled")}
        requested = {kind for kind, active in enabled.items() if active}
        supported = self.maintenance_driver.kinds if self.maintenance_driver else set()
        if not native and not self.plan.get("refill", {}).get("enabled"):
            supported = supported - {"refill"}
        return requested & supported, requested - supported

    def requires_troop_composition(self, commander=None):
        """Distinguish exact army requirements from optional reserve management."""
        troops = self.plan.get("troops", {})
        policies = (troops,)
        if commander is not None:
            override = next((rule for name, rule in troops.get("commanders", {}).items()
                             if normalized(name) == normalized(commander)), {})
            policies += (override,)
        return any(policy.get(key) for policy in policies for key in ("manual", "ratios", "include", "exclude"))

    def action_status(self, requested, schedule, now, sweep_block):
        """Summarize the live runner's controls and its last verified observations."""
        mode = (self.run_context or {}).get("mode", "continuous")
        pending, dispatch = self.maintenance.pending, self.journal["pending"]
        driver = self.maintenance_driver
        adapters = driver.kinds if driver else set()
        supported = {"sweep"} | adapters
        configured = {kind: kind in requested for kind in KINDS}
        rules = self.rules()
        selection = self.plan.get("selection", {})
        configured["sweep"] = bool(rules or self.plan.get("sweep") or selection.get("include"))
        outfit = self.plan.get("outfit", ())
        configured["outfit"] = bool(outfit)

        run_block = ""
        if self.plan_error:
            run_block = "Effective plan is unreadable or invalid"
        elif self.plan.get("paused"):
            run_block = "Plan paused"
        elif self.finished_once or self.stop_requested() or self.state.startswith("stopped"):
            run_block = "Runner stopped or stopping"
        elif mode == "casualty recovery":
            run_block = "Run is limited to casualty recovery"
        elif mode in ("refill survey", "levy survey", "recall survey", "map survey"):
            run_block = "Run is limited to maintenance observation"

        block = run_block
        if not block and dispatch:
            block = "Earlier dispatch still needs a matching receipt"
        if not block and any(order["binding"] != self.binding for order in self.journal["marches"]):
            block = "An unresolved march belongs to another emulator"
        if not block and pending and pending["binding"] != self.binding:
            block = "A pending maintenance receipt belongs to another emulator"
        session = self.journal["sessions"].get(self.plan.get("session_id"))
        if not block and session and session["binding"] != self.binding:
            block = "The effective session belongs to another emulator"
        if not block and mode not in ("heal", "training"):
            block = self.cap_reason()
        composition_block = self.requires_troop_composition() and (
            "refill" not in adapters or not self.plan.get("refill", {}).get("enabled"))

        result = {}
        for kind, enabled in configured.items():
            subject_status = {}
            available = kind in supported
            if self.plan_error:
                enabled = None
            if pending and kind == pending["kind"]:
                state, reason = "Pending verification", "Awaiting the exact maintenance receipt"
                if pending["binding"] != self.binding:
                    reason = "The pending receipt belongs to another emulator"
                elif not available or self.once:
                    reason = "The pending receipt needs its qualified adapter and run mode"
                elif pending["session_id"] != self.plan.get("session_id"):
                    reason = "The pending receipt belongs to a different session"
                elif run_block:
                    reason = run_block
                elif pending.get("receipt_retry_at", 0) > now:
                    reason = "Waiting for the next exact receipt check"
                subject = pending.get("commander") or pending.get("queue_id")
                if subject:
                    subject_status[subject] = "Unresolved"
            elif enabled is None:
                state, reason = "Blocked", "Effective plan is unreadable or invalid"
            elif not enabled:
                state, reason = "Disabled", "No matching action in the effective plan"
            elif kind == "outfit":
                excluded = exclusions(self.plan)
                subject_status = {job["commander"]: ("Excluded by the effective plan"
                                  if normalized(job["commander"]) in excluded else "Exact quantity retained in the plan")
                                  for job in outfit}
                queued = any(normalized(job["commander"]) not in excluded for job in outfit)
                state, reason = (("Unavailable", "Legacy outfit writes require verified exact refill") if queued
                                 else ("No queued job", "Every outfit commander is excluded"))
            elif not available:
                state = "Unavailable"
                reason = ("No live maintenance adapter loaded for this run" if driver is None
                          else "The loaded maintenance adapter does not implement this action")
            elif block:
                state, reason = "Blocked", block
            elif mode in ("heal", "training") and mode != kind:
                state, reason = "Blocked", f"This run is limited to one {mode} visit"
            elif self.once and kind != "sweep":
                state, reason = "Blocked", "One sweep mode skips this action"
            elif kind in KINDS:
                state, reason, subject_status = self.maintenance_action_status(kind, schedule, now, pending)
            elif composition_block:
                state, reason = "Blocked", "The configured troop composition requires verified automatic refill"
            elif not rules:
                state, reason = "Blocked", "No sweep commander remains after the plan exclusions"
            elif self.once and requested:
                state, reason = "Blocked", "Configured maintenance requires a continuous or dedicated run"
            elif sweep_block:
                state, reason = "Waiting", sweep_block
            else:
                state, reason = "Awaiting observation", "Needs a current eligible target and exact army quote"
            result[kind] = {"configured": enabled, "supported": available, "state": state,
                            "reason": reason, "subjects": subject_status}
        return result

    def maintenance_action_status(self, kind, schedule, now, pending):
        if kind == "refill" and kind not in self.maintenance_kinds()[0]:
            return "Blocked", "Enable automatic refill to apply the configured troop composition", {}
        if not self.plan.get("session_id"):
            return "Blocked", "Maintenance needs a session ID for durable budgets", {}
        if pending:
            return "Blocked", "Earlier maintenance still needs an exact receipt", {}
        if self.status_tasks is None:
            return "Awaiting observation", "Waiting for the scheduler to check this action", {}
        subjects = [subject or "" for action, subject in self.status_tasks if action == kind]
        return_jobs = ({name: return_job_identity(order) for name, order in self.current_return_orders().items()}
                       if kind == "recall_speedup" else {})
        blocked = {subject or "Last check": "Earlier submission has no exact receipt"
                   for subject in subjects if self.maintenance.unresolved_for(kind, subject, return_job=return_jobs.get(subject))}
        if subjects and len(blocked) == len(subjects):
            return "Pending verification", "Earlier submission reserved this action", blocked
        subjects = [subject for subject in subjects if (subject or "Last check") not in blocked]
        if not subjects:
            reason = {"refill": "No named or verified automatic commander is eligible for a refill check",
                      "recall_speedup": "No verified return route is eligible for a speedup check"}
            return "Waiting", reason.get(kind, "No eligible subject for the current plan"), {}
        checks = schedule.get(kind, {})
        outcomes = {subject: checks.get(subject, {}) for subject in subjects}
        details = {**blocked, **{subject or "Last check": entry.get("reason", "No observation yet")
                                for subject, entry in outcomes.items() if subject or entry}}
        if kind == "refill" and all("full_troops" in entry for entry in outcomes.values()):
            return "Waiting", "Armies were verified full. A changed troop count or battle will recheck them.", details
        if all(entry.get("at", 0) > now or "full_troops" in entry for entry in outcomes.values()):
            return "Waiting", "Scheduled after the last observed check", details
        return "Inspection due", "Needs a current screen observation and policy check", details

    def maintenance_tasks(self, kinds):
        roster = self.maintenance_roster()
        returns = self.current_return_orders() if "recall_speedup" in kinds else {}
        roster["return_routes"] = self.current_return_routes(returns)
        roster["return_jobs"] = {name: return_job_identity(order) for name, order in returns.items()}
        subjects = {"refill": sorted(roster["named"]) + sorted(roster["verified_auto"]),
                    "training": self.plan.get("training", {}).get("queues", ()), "heal": (None,),
                    "owned_speedup": (None,), "recall_speedup": sorted(returns), "levy": (None,)}
        return roster, [(kind, subject) for kind in KINDS if kind in kinds for subject in subjects[kind]]

    def runnable_maintenance_tasks(self, roster, tasks):
        session = self.plan.get("session_id")
        entries = self.maintenance.schedule(session, self.revision)["entries"]
        for kind, subject in tasks:
            entry = entries.get(kind, {}).get(subject or "", {})
            if ("full_troops" not in entry and self.maintenance.unresolved_for(
                    kind, subject, return_job=roster["return_jobs"].get(subject) if kind == "recall_speedup" else None) is None):
                yield (kind, subject), entry

    def handle_maintenance(self, *, only=None):
        self.next_maintenance_check = None
        self.status_tasks = None
        if self.maintenance.pending is not None:
            driver = self.maintenance_driver
            if self.maintenance.pending["binding"] != self.binding:
                self.report("pending maintenance belongs to another emulator")
                self.finished_once, self.exit_code = True, 1
                return True
            if (driver is None or self.once or self.maintenance.pending["kind"] not in driver.kinds
                    or self.maintenance.pending["session_id"] != self.plan.get("session_id")):
                return False
            if self.now() < self.maintenance.pending.get("receipt_retry_at", 0):
                self.next_maintenance_check = self.maintenance.pending["receipt_retry_at"]
                return False
            kind, subject = self.maintenance.pending["kind"], self.maintenance.pending.get("queue_id")
            try:
                reason = self.maintenance.reconcile(driver)
            except ScreenStalled as error:
                self.action_allowed()
                self.maintenance.defer_pending_receipt()
                reason = f"maintenance receipt check deferred: {error}"
            if self.maintenance.isolate_pending():
                reason = f"{reason}; affected action reserved, independent maintenance can continue"
            if self.maintenance.pending:
                self.next_maintenance_check = self.maintenance.pending["receipt_retry_at"]
            self.observe_maintenance(kind, subject, reason)
            self.report(reason)
            if not self.leave_maintenance(driver):
                raise ScreenStalled("maintenance receipt check did not return to the map")
            return False

        kinds, unsupported = self.maintenance_kinds()
        driver = self.maintenance_driver
        if not kinds and not unsupported:
            return False
        if self.once:
            self.report("maintenance requested; use continuous or a dedicated maintenance mode")
            self.finished_once, self.exit_code = True, 1
            return True
        if not kinds:
            return False
        session_id = self.plan.get("session_id")
        if not session_id:
            self.report("maintenance needs a session ID for durable budgets")
            self.nap(15)
            return True

        roster, self.status_tasks = self.maintenance_tasks(kinds)
        tasks = [task for task, _ in self.runnable_maintenance_tasks(roster, self.status_tasks)]

        def scheduled_entry(task):
            return self.maintenance.next_check(session_id, self.revision, *task)

        def due(task):
            return scheduled_entry(task).get("at", 0)

        inspected = False
        started = self.monotonic()
        visit_started = self.now()
        initial_captures = self.capture_count
        initial_ocr_calls = getattr(self.r, "ocr_calls", 0)
        visited = []
        one_visit = getattr(driver, "one_visit_per_cycle", False) is True
        candidates = tasks if only is None else [task for task in tasks if task[0] == only]
        def visit_priority(task):
            entry = scheduled_entry(task)
            deadline = entry.get("at", 0)
            scheduled_due = 0 < deadline <= visit_started
            return (not (scheduled_due and entry.get("native_deadline") is True), not scheduled_due,
                    deadline, one_visit and task[0] != "heal")

        for kind, subject in sorted(candidates, key=visit_priority):
            if due((kind, subject)) > self.now():
                break
            inspected = True
            try:
                self.workflow_checkpoint()
                if (kind == "refill" and occupied(self.journal["marches"], commander=subject)
                        and not self.requalify_expired_refill(driver, subject)):
                    reason = "expired order still needs the named in-town Army"
                    retry = getattr(driver, "unreadable_retry_seconds", 120)
                    schedule = self.maintenance.updated_schedule(session_id, self.revision, kind, subject,
                                                                 self.now() + retry, reason)
                    self.maintenance.save({**self.maintenance.data, "schedule": schedule})
                else:
                    reason = self.maintenance.step(kind, self.plan, self.revision, driver, self.action_allowed,
                                                   subject=subject, roster=roster)
            except ObserverUnavailable:
                raise
            except WorkflowRecheck as error:
                self.action_allowed()
                if self.maintenance.pending is None:
                    retry = getattr(driver, "unreadable_retry_seconds", 120)
                    schedule = self.maintenance.updated_schedule(session_id, self.revision, kind, subject,
                                                                 self.now() + retry, str(error))
                    self.maintenance.save({**self.maintenance.data, "schedule": schedule})
                raise
            except (InputNotInvoked, ScreenStalled) as error:
                self.action_allowed()
                if self.maintenance.pending is not None:
                    self.maintenance.defer_pending_receipt()
                    reason = f"maintenance submission still needs its exact receipt: {error}"
                else:
                    reason = f"maintenance input could not be verified before submission: {error}"
                    retry = getattr(driver, "unreadable_retry_seconds", 120)
                    schedule = self.maintenance.updated_schedule(session_id, self.revision, kind, subject,
                                                                 self.now() + retry, reason)
                    self.maintenance.save({**self.maintenance.data, "schedule": schedule})
            self.observe_maintenance(kind, subject, reason)
            visited.append({"kind": kind, "subject": subject, "outcome": reason})
            if self.maintenance.pending is not None:
                self.report(reason)
                break
            if reason == "maintenance verified" or one_visit:
                break
        if inspected:
            recovered = self.leave_maintenance(driver)
            elapsed_ms = (self.monotonic() - started) * 1000
            self.maintenance_dwell_ms.append(elapsed_ms)
            self.maintenance_visits.append({"started_at": visit_started, "elapsed_ms": round(elapsed_ms),
                                            "captures": self.capture_count - initial_captures,
                                            "ocr_calls": getattr(self.r, "ocr_calls", 0) - initial_ocr_calls,
                                            "checks": visited, "map_restored": recovered})
            if not recovered:
                raise ScreenStalled("maintenance check did not return to a verified sweep screen")
        pending = self.maintenance.pending
        self.next_maintenance_check = (pending.get("receipt_retry_at") if pending
                                       else min((due(task) for task in tasks), default=None))
        if any(visit["outcome"] == "maintenance verified" for visit in visited):
            self.report("maintenance verified")
        return False

    def leave_maintenance(self, driver):
        shared = getattr(driver, "shares_navigation_recovery", False) is True
        try:
            if not shared:
                self.check_dwell()
            if driver.return_to_sweep(self.action_allowed):
                return True
        except ScreenStalled:
            pass  # The fallback verifies the current surface for legacy drivers.
        if shared:
            return False
        recover = getattr(driver, "recover_to_sweep", None)
        if recover is None:
            return False
        try:
            with self.watch_screen("verify maintenance exit", 10, failed_evidence=("maintenance-refused", {})):
                return recover()
        except ScreenStalled:
            return False

    @staticmethod
    def sweep_completion_eta(order):
        eta = order.get("eta_at")
        return max(eta, order.get("engaged_until", 0)) if eta is not None else None

    def report_watch_until(self, order):
        eta = self.sweep_completion_eta(order)
        if eta is None or order.get("home") is None:
            return float("inf")
        return max(eta + REPORT_RETURN_WINDOW, self.maintenance_return_windows.get(order.get("attempted_at"), 0))

    def protect_returns_during_maintenance(self, started_at):
        """Keep observing returns whose report window overlapped an already-started visit."""
        now = self.now()
        for order in self.journal["marches"]:
            eta, key = self.sweep_completion_eta(order), order.get("attempted_at")
            if (order.get("binding") == self.binding and order.get("home") is not None and key is not None
                    and order.get("report_checked_at") is None and eta is not None
                    and started_at <= eta + REPORT_RETURN_WINDOW
                    and eta <= now <= eta + REPORT_RETURN_WINDOW + MAX_MAINTENANCE_VISIT):
                self.maintenance_return_windows[key] = min(now + REPORT_RETURN_WINDOW,
                                                           eta + REPORT_RETURN_WINDOW + MAX_MAINTENANCE_VISIT)

    def deferred_maintenance_at(self, budget):
        now = self.now()
        deadlines = [eta + REPORT_RETURN_WINDOW for order in self.journal["marches"]
                     if order.get("binding") == self.binding and order.get("report_checked_at") is None
                     and order.get("home") is not None and (eta := self.sweep_completion_eta(order)) is not None
                     and -REPORT_RETURN_WINDOW < eta - now <= budget + 2]
        fort_eta = (self.fort_transfers.next_due(include_rechecks=False)
                    if self.fort_transfer_driver is not None else None)
        if fort_eta is not None and fort_eta - now <= budget + 2:
            deadlines.append(max(now, fort_eta))
        return min(deadlines, default=None)

    def observe_march_rail_due(self):
        """Schedule known outbound or engaged timers without inspecting individual marches."""
        read = getattr(self.r, "march_rail_matches", None)
        if read is None or not self.has_fresh_frame():
            return
        orders = {order["attempted_at"]: order for order in self.journal["marches"]
                  if order.get("binding") == self.binding and order.get("shortcut_portrait") is not None
                  and order.get("report_checked_at") is None}
        if not orders or self.search_scene(self.last_im) != "map":
            return
        matches = read(self.last_im, {key: order["shortcut_portrait"] for key, order in orders.items()})
        activity = getattr(self.r, "march_rail_activity", None)
        states = {y: state for y, _, state in activity(self.last_im)} if activity is not None else {}
        next_rounds = {}
        outbound = []
        for key, (row, seconds) in matches.items():
            status = states.get(row)
            if status in ("returning_victory", "returning_defeat"):
                self.march_rail_due.pop(key, None)
                continue
            order = orders[key]
            expected = self.sweep_completion_eta(order)
            if (status == "draw" and expected is not None and expected <= self.last_frame_at
                    and order.get("session_id") == self.plan.get("session_id")):
                self.record_return_status(self.last_im, order, row, status, matched=False)
                next_rounds[key] = self.record_next_battle_round(order, self.last_frame_at, seconds)
                self.march_rail_due[key] = self.frame_received_at + max(0, seconds - 2)
                continue
            if expected is None or abs(expected - self.last_frame_at - seconds) > MARCH_SHORTCUT_TIMER_TOLERANCE:
                continue
            self.march_rail_due[key] = self.frame_received_at + max(0, seconds - 2)
            coordinates = order.get("coordinates")
            if (status == "marching" and not order.get("dispatch_unverified") and not order.get("engaged_until")
                    and isinstance(coordinates, list) and len(coordinates) == 2
                    and all(type(axis) is int for axis in coordinates)):
                outbound.append({"attempted_at": key, "commander": order["commander"],
                                 "coordinates": coordinates, "remaining_seconds": seconds})
        if (len(outbound) == len({normalized(order["commander"]) for order in outbound})
                == len({tuple(order["coordinates"]) for order in outbound})):
            outbound.sort(key=lambda order: order["attempted_at"])
            overlap = tuple(order["attempted_at"] for order in outbound)
            if overlap != self.observed_outbound_overlap:
                self.observed_outbound_overlap = overlap
                if outbound:
                    self.observe_event("outbound_overlap", verified=True, observed_at=self.last_frame_at,
                                       marches=outbound)
        if next_rounds:
            updated = [next_rounds.get(order["attempted_at"], order) for order in self.journal["marches"]]
            self.save_journal(self.journal["pending"], self.journal["receipts"], marches=updated)

    def report_due_at(self, order):
        if order.get("report_checked_at") is not None:
            return float("inf")
        if self.now() > self.report_watch_until(order):
            return float("inf")
        key = order.get("attempted_at")
        if key is None:
            return self.sweep_completion_eta(order) or float("inf")
        due = self.completion_polls.get(key, key + 5)
        if order.get("engaged_until", 0):
            due = max(order["engaged_until"] - 2, self.completion_polls.get(key, 0))
        rail_due = self.march_rail_due.get(key)
        if rail_due is not None:
            due = max(due, self.now() + rail_due - self.monotonic())
        return due

    def next_report_at(self):
        orders = self.journal["marches"]
        if self.journal["pending"] is not None:
            orders = [*orders, self.journal["pending"]]
        due = min((self.report_due_at(order) for order in orders), default=float("inf"))
        return due if due != float("inf") else None

    def has_fresh_frame(self):
        return self.is_current_frame(self.last_im) and 0 <= self.now() - self.last_frame_at <= 1.5

    def report_return_shortcut(self, frame, order):
        """Locate a current return candidate without moving focus or opening reports."""
        portrait, eta = order.get("shortcut_portrait"), self.sweep_completion_eta(order)
        before, key = order.get("report_badge_before"), order.get("attempted_at")
        now = self.now()
        if (portrait is None or eta is None or type(before) is not int or key is None
                or order.get("binding") != self.binding or order.get("report_checked_at") is not None
                or key in self.focused_return_orders
                or now > self.report_watch_until(order) or frame is not self.last_im or not self.has_fresh_frame()
                or (now < eta and key in self.early_return_focus)):
            return None
        badge = self.r.report_badge(frame)
        if badge is None or badge <= before or self.search_scene(frame) != "map":
            return None
        row = self.r.matching_return_shortcut(frame, portrait)
        if row is None:
            return None
        activity = getattr(self.r, "march_rail_activity", None)
        status = next((state for y, _, state in activity(frame) if y == row), None) if activity else None
        accepted = status not in ("marching", "draw") and (status is not None or now >= eta - 2)
        self.record_return_status(frame, order, row, status, matched=accepted)
        return row if accepted else None

    def record_return_status(self, frame, order, row, status, *, matched):
        if self.decision_evidence is None or not self.is_current_frame(frame):
            return
        box = Reader.march_shortcut_badge_bounds(frame, row)
        if box is None:
            return
        interpretation = {"draw": "Crossed flags indicate another battle round",
                          "marching": "Countdown has no return badge",
                          "returning_victory": "Green sword indicates a victorious return",
                          "returning_defeat": "Red sword indicates a defeated return"}.get(status, "Return badge unreadable")
        if matched and status is None:
            interpretation = "Return candidate by timer with an unreadable badge"
        self.decision_evidence.record_gate(self.trace_epoch + self.capture_count, "return_rail_status", matched=matched,
                                           interpretation=interpretation, regions=(("Status badge", *box),))
        identity = order["attempted_at"], status
        if not matched and identity not in self.return_status_archives:
            self.return_status_archives.append(identity)
            self.retain_decision_evidence("return-refused", interpretation, current_only=True,
                                          commander=order["commander"], rail_row=row, rail_status=status)

    def focus_due_return(self, frame, order):
        """Inspect a known army once and require its exact return route before reading a report."""
        row = self.report_return_shortcut(frame, order)
        if row is None:
            return None
        focused = self.early_return_focus if self.now() < self.sweep_completion_eta(order) else self.focused_return_orders
        previous_input = self.previous_input
        try:
            with self.watch_screen("check current sweep return", 6):
                self.tap(pt(58, row), verified_frame=frame)
                return self.wait_for(lambda image: self.r.current_sweep_finished(image, order), limit=3)
        except ScreenStalled:
            return None
        finally:
            if self.previous_input != previous_input:
                focused.add(order["attempted_at"])

    def observed_return(self, frame, order):
        read_completion = getattr(self.r, "current_sweep_finished", None)
        key = order.get("attempted_at")
        if key is None:
            return False
        eta = self.sweep_completion_eta(order) or key + order.get("march_seconds", 0)
        return bool(read_completion and order.get("binding") == self.binding
                    and order.get("report_checked_at") is None and self.last_frame_at >= key
                    and self.now() <= eta + REPORT_RETURN_WINDOW + MAX_MAINTENANCE_VISIT
                    and read_completion(frame, order))

    def check_due_report(self, order, *, quick, observe_only=False, focus_due=False):
        now = self.now()
        key = order.get("attempted_at")
        if (key is None or order.get("binding") != self.binding or order.get("report_checked_at") is not None
                or not getattr(self.r, "current_sweep_finished", None)):
            return False
        frame = self.last_im if self.has_fresh_frame() else None
        if frame is None or not self.observed_return(frame, order):
            if observe_only and (not focus_due or frame is None):
                return False
            if not observe_only:
                if now < self.report_due_at(order):
                    return False
                self.completion_polls[key] = now + 3
                if frame is None:
                    frame = self.shot()
                    if self.observed_return(frame, order):
                        return self.open_current_report(order, frame, quick=quick)
                eta, baseline = self.sweep_completion_eta(order), order.get("report_badge_before")
                if (eta is not None and eta <= now <= self.report_watch_until(order)
                        and order.get("shortcut_portrait") is not None and type(baseline) is int
                        and key not in self.return_rail_reveals and self.search_scene(frame) == "search"):
                    badge = self.r.report_badge(frame)
                    if badge is not None and badge > baseline:
                        # Mobs covers the rail. Reveal it once for this due order, then verify the same return.
                        previous_input = self.previous_input
                        try:
                            with self.watch_screen("reveal rail for due sweep return", 5):
                                frame = self.leave_known_screen(frame)
                        except ScreenStalled:
                            frame = None
                        finally:
                            if self.previous_input != previous_input:
                                self.return_rail_reveals.add(key)
                        if frame is None:
                            return False
                        if self.observed_return(frame, order):
                            return self.open_current_report(order, frame, quick=quick)
            frame = self.focus_due_return(frame, order)
            if frame is None:
                return False
        return self.open_current_report(order, frame, quick=quick)

    def open_current_report(self, order, frame, *, quick):
        pending, marches = self.journal["pending"], self.journal["marches"]
        if not self.is_current_frame(frame) or (order != pending and order not in marches):
            return False
        self.action_allowed()
        now, key = self.now(), order["attempted_at"]
        checked = {**order, "eta_at": order.get("eta_at", now), "report_checked_at": now}
        checked.pop("dispatch_unverified", None)
        active = [checked if current == order else current for current in marches]
        if pending == order:
            active.append(checked)
            pending = None
        self.save_journal(pending, self.journal["receipts"], marches=active)
        self.completion_polls.pop(key, None)
        self.march_rail_due.pop(key, None)
        self.maintenance_return_windows.pop(key, None)
        self.observe_event("progress", verified=True, id=f"return:{key}", reason="matching sweep return and unread report")
        if self.check_reports(checked, quick=quick, initial_frame=frame):
            return True
        self.report_checks_without_match += 1
        self.report(f"matching report could not be verified for {order['commander']}; receipt held")
        return False

    def check_observed_reports(self, orders, *, quick, focus_due=False):
        return self.has_fresh_frame() and any(
            self.check_due_report(order, quick=quick, observe_only=True, focus_due=focus_due) for order in orders)

    def next_fort_observation(self):
        return self.fort_transfers.next_due(include_rechecks=hasattr(self.fort_transfer_driver, "focus_arrival"))

    def fort_receipt_due(self):
        due = self.next_fort_observation()
        return due is not None and due <= self.now()

    def scheduled_work_due(self):
        return self.fort_receipt_due() or (self.has_fresh_frame() and any(
            self.observed_return(self.last_im, march) or self.report_return_shortcut(self.last_im, march) is not None
            for march in self.journal["marches"]))

    def idle_maintenance(self, *, only=None):
        """Use a verified pause in sweeping without taking over a fresh report window."""
        pending = self.maintenance.pending
        driver = self.maintenance_driver
        if not pending and not driver:
            return False
        budget = MAX_MAINTENANCE_VISIT if getattr(driver, "one_visit_per_cycle", False) is True else 22
        defer_until = self.deferred_maintenance_at(budget) if driver else None
        if defer_until is not None:
            self.next_maintenance_check = defer_until
            return False
        started_at = self.now()
        phase = "maintenance reconciliation" if pending else "maintenance"
        with self.watch_screen(phase, budget, failed_evidence=("maintenance-refused", {"pending": pending})):
            handled = self.handle_maintenance() if only is None else self.handle_maintenance(only=only)
            if handled:
                return True
        self.protect_returns_during_maintenance(started_at)
        if self.check_observed_reports(self.journal["marches"], quick=not self.once and self.concurrency() != 1):
            self.report("battle verified")
            return True
        return False

    def due_scheduled_maintenance(self, *, native_only=False):
        """Identify elapsed maintenance timers and optionally ignore local retry schedules."""
        session = self.plan.get("session_id")
        if not session or not self.maintenance_driver:
            return False
        kinds, _ = self.maintenance_kinds()
        roster, tasks = self.maintenance_tasks(kinds)
        now = self.now()
        return any(0 < entry.get("at", 0) <= now and (not native_only or entry.get("native_deadline") is True)
                   for _, entry in self.runnable_maintenance_tasks(roster, tasks))

    def observe_forts_when_idle(self, *, continue_only=False):
        """Resume verified fort work before starting another optional idle visit."""
        if (not self.plan.get("forts", {}).get("enabled") or not self.observer
                or self.journal["pending"] is not None or self.maintenance.pending is not None
                or self.scheduled_work_due()):
            return False
        catalog = self.fort_catalog
        surveys = []
        if catalog and catalog["revision"] == self.revision:
            if self.resume_owned_fort_preparation(catalog):
                return True
            if not self.unsurveyed_owned_forts(catalog):
                return False
            surveys = catalog.get("surveys", [])
        if (continue_only or self.due_scheduled_maintenance(native_only=True)
                or self.deferred_maintenance_at(12) is not None):
            return False
        with self.watch_screen("open owned fort list", 12, failed_evidence=("fort-catalog", {})):
            page = self.open_owned_fort_list(self.last_im)
            if not self.is_current_frame(page):
                self.retain_decision_evidence("fort-catalog", "native land list unverified")
                return False
            self.fort_catalog = {"revision": self.revision, "at": self.now(), "state": "opening native land list",
                                 "surveys": surveys}
            catalog = self.r.owned_fort_catalog(page, self.local_owner, self.local_home)
            self.fort_catalog["state"] = "owned fort list verified" if catalog is not None else "land overview unverified"
            if catalog is not None:
                self.fort_catalog.update(catalog)
                self.mark_workflow_progress(("owned-fort-catalog", self.revision))
            self.annotate_decision_frame(page, "fort_catalog", **self.fort_catalog)
            self.retain_decision_evidence("fort-catalog", self.fort_catalog["state"])
        state = self.fort_catalog["state"]
        if self.is_current_frame(page):
            if self.fort_catalog.get("visible_forts"):
                with self.watch_screen("survey owned fort search", 18, failed_evidence=("fort-survey", {})):
                    surveyed = self.survey_owned_fort_origin(page)
                if surveyed:
                    state = self.fort_catalog["survey"]["state"]
                    if state in {"native fort origin verified", "native fort search count verified"}:
                        self.report(state)
                        return True
                    page = self.last_im
            if self.is_current_frame(page) and self.recover_native_map(page) is None:
                self.log("Fort observation could not verify the return to the map")
        self.report(state)
        return True

    def open_owned_fort_list(self, frame=None):
        """Wait for the actual land counter after Back, then open one verified overview."""
        if self.is_current_frame(frame) and self.has_fresh_frame() and self.r.land_overview_title(frame):
            return frame
        frame = self.to_map()
        if not self.is_current_frame(frame):
            return None
        entry = None

        def counter_ready(view):
            nonlocal entry
            if (self.search_scene(view) != "map" or self.r.overworld_modal(view) is not None
                    or self.r.army_order_footer_visible(view) or not self.r.world_map_menu_visible(view)):
                return False
            entry = self.r.land_overview_entry(view)
            return entry is not None

        if not counter_ready(frame) or not self.has_fresh_frame():
            frame = self.wait_for(counter_ready, limit=3)
        if not self.is_current_frame(frame) or not self.has_fresh_frame() or entry is None:
            return None
        self.tap(entry, verified_frame=frame)
        return self.wait_for(self.r.land_overview_title, limit=4)

    def focus_owned_fort(self, overview, base):
        """Select the exact native catalog entry and return its first settled map frame."""
        if (not self.is_current_frame(overview) or self.journal["pending"] is not None
                or self.maintenance.pending is not None):
            return None
        catalog = self.r.owned_fort_catalog(overview, self.local_owner, self.local_home)
        entries = [row for row in (catalog or {}).get("visible_forts", ())
                   if row["base"] == base and row["access"] == "owned"]
        if len(entries) != 1:
            return None
        self.fort_map_base = None
        self.tap(entries[0]["point"], verified_frame=overview)
        def settled(view):
            return (self.r.overworld_modal(view) is None and not self.r.army_order_footer_visible(view)
                    and self.search_scene(view) == "map" and self.r.world_map_menu_visible(view))

        frame = self.wait_for(settled, limit=5)
        if self.is_current_frame(frame):
            read_controls = getattr(self.r, "owned_fort_controls", None)
            identity = entries[0]["name"], self.local_owner, base
            controls = read_controls(frame, *identity, catalog_owner_verified=True) if read_controls else None
            locate_tile = getattr(self.r, "centered_owned_tile", None)
            point = locate_tile(frame) if controls is None and read_controls and locate_tile else None
            if point is not None:
                self.mark_workflow_progress(("owned fort list highlighted its tile", base))
                self.annotate_decision_frame(frame, "fort_tile_highlight", base=base, keep_for_phase=True)
                self.tap(point, verified_frame=frame)
                frame = self.wait_for(lambda view: settled(view) and read_controls(
                    view, *identity, catalog_owner_verified=True), limit=4)
                if frame is None:
                    frame = self.last_im
                if not self.is_current_frame(frame) or not settled(frame):
                    return None
                controls = read_controls(frame, *identity, catalog_owner_verified=True)
            self.annotate_decision_frame(frame, "fort_focus", base=base, name=entries[0]["name"], controls=controls,
                                         keep_for_phase=True)
            self.observe_scene(frame, "map")
            if controls is not None:
                self.fort_map_base = base
            if controls is not None and self.fort_catalog is not None and self.fort_catalog.get("survey", {}).get("base") == base:
                self.fort_catalog["survey"].update(occupied_slots=controls["occupied_slots"], capacity=controls["capacity"])
                self.mark_workflow_progress(("owned fort card", base))
            return frame
        return None

    def unsurveyed_owned_forts(self, catalog):
        settings = self.plan["forts"]
        excluded = set(configured_coordinates(settings.get("excluded", []), "forts.excluded"))
        now = self.now()
        seen = {tuple(survey["base"]) for survey in catalog.get("surveys", ())
                if ("result_count" in survey and not survey.get("scope_recheck"))
                or now < survey.get("retry_at", float("inf"))}
        return [row for row in catalog.get("visible_forts", ()) if row["access"] == "owned"
                and row["base"] != self.local_home and row["base"] not in excluded and row["base"] not in seen]

    def prior_viable_forts(self):
        """Use the previous runner's observations only to order fresh native surveys."""
        report = self.prior_fort_report
        if (not self.plan.get("session_id") or report.get("session_id") != self.plan["session_id"]
                or report.get("effective_plan_revision") != self.revision or report.get("emulator") != self.binding[0]):
            return set()
        forts = report.get("forts") or {}
        hints = forts.get("survey_priority")
        if hints is None:
            return self.fort_priority_bases(forts.get("catalog") or {}, set())
        if (not isinstance(hints, dict) or self.local_home is None or hints.get("home") != list(self.local_home)
                or hints.get("binding") != list(self.binding)):
            return set()
        return {tuple(base) for base in hints.get("bases", ()) if self.valid_fort_base(base)}

    @staticmethod
    def valid_fort_base(base):
        return (isinstance(base, (list, tuple)) and len(base) == 2
                and all(type(value) is int and 0 <= value <= 9999 for value in base))

    def fort_priority_bases(self, catalog, bases):
        for survey in catalog.get("surveys", ()):
            if (not isinstance(survey, dict) or not self.valid_fort_base(survey.get("base"))
                    or survey.get("origin") != survey["base"]):
                continue
            base = tuple(survey["base"])
            count, capacity, occupied_slots = (survey.get(key) for key in ("result_count", "capacity", "occupied_slots"))
            has_capacity = type(capacity) is type(occupied_slots) is int and 0 <= occupied_slots <= capacity
            if count == 0 or (has_capacity and occupied_slots == capacity):
                bases.discard(base)
            elif has_capacity and (survey.get("eligible_targets") or type(count) is int and count > 0):
                bases.add(base)
        return bases

    def fort_survey_priority(self):
        if self.local_home is None or not self.plan.get("forts", {}).get("enabled"):
            return None
        catalog = self.fort_catalog or {}
        bases = self.prior_viable_forts()
        if catalog.get("revision") == self.revision:
            bases = self.fort_priority_bases(catalog, bases)
        return {"home": list(self.local_home), "binding": list(self.binding), "bases": sorted(bases)}

    def survey_owned_fort_origin(self, page):
        preferred_bases = configured_coordinates(self.plan["forts"].get("preferred", []), "forts.preferred")
        preferred = {base: order for order, base in enumerate(preferred_bases)}
        home = self.local_home
        available = self.unsurveyed_owned_forts(self.fort_catalog)
        if not available or self.deferred_maintenance_at(10) is not None:
            return False
        surveyed_bases = {previous["base"] for previous in self.fort_catalog["surveys"]}
        prior_viable = self.prior_viable_forts()
        row = min(available, key=lambda item: (preferred.get(item["base"], len(preferred)),
                                              item["base"] in surveyed_bases,
                                              item["base"] not in prior_viable,
                                              (item["base"][0] - home[0]) ** 2 + (item["base"][1] - home[1]) ** 2))
        survey = {"base": row["base"], "name": row["name"], "state": "native fort map location unverified",
                  "retry_at": self.now() + SEARCH_RETRY_SECONDS}
        self.fort_catalog["survey"] = survey
        self.fort_catalog["surveys"] = [previous for previous in self.fort_catalog["surveys"]
                                       if previous["base"] != row["base"]]
        self.fort_catalog["surveys"].append(survey)
        frame = self.focus_owned_fort(page, row["base"])
        if self.is_current_frame(frame):
            panel = self.open_search_panel(frame)
            if self.is_current_frame(panel):
                scope = self.r.panel(panel)
                level, origin, index, count = scope
                if origin == row["base"] and level is not None:
                    self.mark_workflow_progress(("fort-search-origin", origin))
                if (origin == row["base"] and level is not None and index is None and count is None
                        and self.deferred_maintenance_at(4) is None):
                    result = self.search_once(scope)
                    verified = self.is_current_frame(result)
                    panel = result if verified else self.last_im
                    level, origin, index, count = self.r.panel(panel) if self.is_current_frame(panel) else (None,) * 4
                    if verified and index is None and count is None:
                        # Search can confirm an empty scope via its explicit notice, without a result counter.
                        index = count = 0
                state = "native fort search origin unreadable"
                if origin != row["base"] and origin is not None:
                    state = "native fort search origin differs"
                elif origin == row["base"] and level is not None:
                    state = "native fort origin verified"
                    self.mark_workflow_progress(("fort-search-origin", origin))
                    if type(index) is int and type(count) is int and (index == count == 0 or 1 <= index <= count):
                        survey["result_count"] = count
                        survey["result_count_observed_at"] = self.last_frame_at
                        self.mark_workflow_progress(("fort-search-count", origin, count))
                        if count:
                            survey["cursor"] = (level, origin, index, count)
                        state = "native fort search count verified"
                survey.update(level=level, origin=origin, state=state)
                self.annotate_decision_frame(panel, "fort_search", keep_for_phase=True, **survey)
        self.retain_decision_evidence("fort-survey", survey["state"])
        return True

    def resume_owned_fort_preparation(self, catalog):
        """Run one remaining observation step during the next idle scheduler cycle."""
        if self.deferred_maintenance_at(10) is not None:
            return False
        minimum = self.plan["forts"].get("minimum_fort_targets", 1)
        now = self.now()
        preferred = configured_coordinates(self.plan["forts"].get("preferred", []), "forts.preferred")
        preference = {base: index for index, base in enumerate(preferred)}
        surveys = sorted(catalog.get("surveys", ()), key=lambda survey: (
            "move_origin_at" not in survey, preference.get(survey["base"], len(preference))))
        inspect_origin = getattr(self.fort_transfer_driver, "observe_origin", None)
        transfer_unconfirmed = any(order["state"] == "submission_unverified" for order in self.fort_transfers.active())
        for survey in surveys:
            scope = survey.get("cursor")
            base = survey["base"]
            if (scope is None or scope[1] != base or scope[3] < minimum or survey.get("scope_recheck")
                    or survey.get("capacity", 0) <= survey.get("occupied_slots", 0)):
                continue
            if "eligible_targets" not in survey:
                if self.observe_fort_transfer_preparation(survey):
                    catalog["survey"] = survey
                    self.report(survey["state"])
                    return True
                continue
            if (len(survey["eligible_targets"]) < minimum or transfer_unconfirmed
                    or now < survey.get("move_retry_at", 0) or survey.get("move_observation") == "transfer attempted"):
                continue
            if inspect_origin and survey.get("move_origin_needed"):
                catalog["survey"] = survey
                try:
                    source = inspect_origin(survey["move_commander"])
                except (ScreenStalled, WorkflowRecheck):
                    survey["move_retry_at"] = self.now() + SEARCH_RETRY_SECONDS
                    raise
                if source is None:
                    survey.update(state="native named settlement army unavailable", move_retry_at=now + SEARCH_RETRY_SECONDS)
                else:
                    survey.pop("move_origin_needed", None)
                    survey.update(state="native named settlement army verified", move_origin_at=source.observed_at,
                                  move_retry_at=self.now())
                self.report(survey["state"])
                return True
            if "move_seconds" in survey and "move_origin_at" not in survey:
                continue
            catalog["survey"] = survey
            attempts = survey.get("move_open_attempts", 0)
            try:
                observed = self.survey_owned_fort_move(survey)
            except (ScreenStalled, WorkflowRecheck):
                if survey.get("move_open_attempts", 0) != attempts:
                    survey["move_retry_at"] = self.now() + SEARCH_RETRY_SECONDS
                raise
            if not observed and survey.get("move_open_attempts", 0) == attempts:
                continue
            survey["move_retry_at"] = self.now() + (0 if survey.get("move_origin_needed") else SEARCH_RETRY_SECONDS)
            if observed:
                if survey.get("move_observation") == "transfer attempted":
                    survey["state"] = "native fort Move attempt awaiting receipt"
                elif survey.get("move_origin_needed"):
                    survey["state"] = "native fort Move quote ready for named origin check"
                else:
                    survey["state"] = ("native fort Move quote verified" if "move_seconds" in survey
                                       else "native army chooser observed after fort Move")
            self.report(survey["state"])
            return True
        return False

    def observe_fort_transfer_preparation(self, survey):
        """Verify targets on the still-current native cursor, preserving the prior count."""
        scope, base = survey["cursor"], survey["base"]
        minimum = self.plan["forts"].get("minimum_fort_targets", 1)

        def matching_scope(frame):
            return (self.is_current_frame(frame) and self.search_scene(frame) == "search"
                    and not self.r.army_order_footer_visible(frame) and self.r.panel(frame) == scope)

        with self.watch_screen("verify owned fort targets", 18, failed_evidence=("fort-targets", {"base": base})):
            frame = self.last_im
            matched = matching_scope(frame)
            if matched and not self.has_fresh_frame():
                matched = matching_scope(self.shot())
            if not matched:
                if not survey.get("scope_recheck"):
                    survey.update(scope_recheck=True, retry_at=self.now() + SEARCH_RETRY_SECONDS)
                return False
            survey.pop("scope_recheck", None)
            matches, remaining, issue = self.read_fort_targets(scope, minimum)
            survey["eligible_targets"] = matches
            if len(survey["eligible_targets"]) >= minimum:
                self.mark_workflow_progress(("owned fort has eligible targets", base))
                survey["state"] = "native fort targets verified"
            elif remaining or issue:
                reason = issue or "scheduled work interrupted the native search"
                survey.update(state="native fort target scan incomplete", scope_recheck=True,
                              retry_at=self.now() + SEARCH_RETRY_SECONDS, targets_unexamined=remaining,
                              target_scan_issue=reason)
                self.log(f"Fort {base}: {reason}; {remaining} results unexamined")
                self.retain_decision_evidence("fort-targets", reason, base=base, targets_unexamined=remaining)
            else:
                survey["state"] = "native fort search completed without enough eligible targets"
        return True

    def read_fort_targets(self, scope, minimum):
        """Use the same native cursor and exclusions as sweeping, without issuing an order."""
        rules = self.rules()
        if not rules:
            return [], scope[3], "no sweeping policies available for this survey"
        old_anchor, old_remaining = self.anchor, self.search_remaining
        self.search_remaining = scope[3]
        general, restricted = [], []
        excluded = exclusions(self.plan)
        candidates = self.search_candidates("fort", scope, set(), exact_origin=scope[1])
        try:
            while len(general) < minimum:
                try:
                    target = next(candidates)
                except StopIteration as stopped:
                    return general + restricted, self.search_remaining, stopped.value
                level, _, name = target
                allowlist = target_commander_allowlist(self.plan, name)
                automatic = (None,) if allowlist is None else allowlist - excluded
                if any(not sweep_target_block(rule, level, name) and
                       any(target_commander_allowed(self.plan, name, commander)
                           for commander in ((rule["commander"],) if rule.get("commander") else automatic))
                       for rule in rules):
                    (general if allowlist is None else restricted).append(target)
            return general + restricted, self.search_remaining, None
        finally:
            candidates.close()
            self.anchor, self.search_remaining = old_anchor, old_remaining

    def survey_owned_fort_move(self, survey):
        """Open the native Move chooser from the exact owned fort in this survey."""
        started_at = self.now()
        base = survey["base"]
        if (survey.get("origin") != base or not survey.get("eligible_targets")
                or self.journal["pending"] is not None or self.maintenance.pending is not None
                or self.deferred_maintenance_at(10) is not None):
            return False
        with self.watch_screen("observe owned fort Move", 18, progress_seconds=8,
                               failed_evidence=("fort-move-preview", {"base": base})):
            page = self.open_owned_fort_list(self.last_im)
            if not self.is_current_frame(page):
                return False
            self.mark_workflow_progress(("fort Move land list", base))
            self.observe_scene(page, "land overview")
            frame = self.focus_owned_fort(page, base)
            identity = survey["name"], self.local_owner, base
            controls = (self.r.owned_fort_controls(frame, *identity, catalog_owner_verified=True)
                        if self.is_current_frame(frame) else None)
            if (controls is None or controls["move"] is None or controls["occupied_slots"] >= controls["capacity"]
                    or self.deferred_maintenance_at(4) is not None or self.scheduled_work_due()):
                return False
            self.mark_workflow_progress(("fort Move available", base))
            self.annotate_decision_frame(frame, "fort_move_source", base=base, controls=controls, keep_for_phase=True)
            fort = Fort(base, "owned", controls["capacity"] - controls["occupied_slots"], self.last_frame_at,
                        self.revision, tuple(self.binding))
            survey["move_observation"] = "unclassified"
            survey["move_open_attempts"] = survey.get("move_open_attempts", 0) + 1
            self.tap(controls["move"], verified_frame=frame)
            destination = (survey["name"], base)
            preview = self.wait_for(lambda view: self.r.fort_move_destination(view, *destination), limit=4)
            observed = self.is_current_frame(preview)
            if observed:
                self.mark_workflow_progress(("fort Move opened army chooser", base))
                survey["move_observation"] = "army chooser"
                if self.deferred_maintenance_at(4) is None and not self.scheduled_work_due():
                    self.observe_fort_move_commander(preview, survey, fort=fort, started_at=started_at)
            current = self.last_im
            if survey["move_observation"] == "transfer attempted":
                # The submitted control closes its own chooser. Back during the fade opens the atlas.
                return True
            if self.is_current_frame(current):
                self.annotate_decision_frame(current, "fort_move_arrival", base=base, scene=survey["move_observation"])
                reason = ({"commander preview": "selected commander for exact native fort Move",
                           "army chooser": "native army chooser after verified fort Move"}
                          .get(survey["move_observation"], "post-Move screen unclassified"))
                self.retain_decision_evidence("fort-move-preview", reason, base=base)
        if self.is_current_frame(current):
            self.recover_native_map(current)
        return observed

    def observe_fort_move_commander(self, frame, survey, *, fort=None, started_at=None):
        """Open one eligible native Move quote and offer it to the qualified transfer adapter."""
        destination = (survey["name"], survey["base"])
        if not self.is_current_frame(frame):
            return
        eligible = [row for row in self.visible_army_rows(frame)
                    if any(self.check_row(row, target)[1] == "" for target in survey["eligible_targets"])]
        if not eligible:
            return
        prepared = survey.get("move_commander") if "move_origin_at" in survey else None
        choice = max(eligible, key=lambda row: (row["name"] == prepared, row["stamina"], row["power"]))
        commander = choice["name"]

        def exact_selection(view):
            selected = self.highlighted_army_rows(view)
            return (len(selected) == 1 and selected[0]["name"] == commander
                    and self.r.fort_move_destination(view, *destination))

        self.annotate_decision_frame(frame, "fort_move_chooser", base=survey["base"],
                                     eligible=eligible, commander=commander, keep_for_phase=True)
        if not exact_selection(frame):
            if not self.tap_army_row(frame, commander):
                return
            frame = self.wait_for(exact_selection, limit=4)
        if self.is_current_frame(frame):
            survey.update(move_observation="commander preview", move_commander=commander,
                          move_stamina=choice["stamina"])
            self.mark_workflow_progress(("fort Move selected commander", survey["base"], commander))
            quote = self.r.fort_move_quote(frame, *destination)
            driver = self.fort_transfer_driver
            if quote is None and getattr(driver, "observe_origin", None):
                def ready_move(view):
                    nonlocal quote
                    if not exact_selection(view):
                        return False
                    quote = self.r.fort_move_quote(view, *destination)
                    return quote is not None

                settled = self.wait_for(ready_move, limit=3)
                if self.is_current_frame(settled):
                    frame = settled
                else:
                    return
            if quote is not None:
                survey.update(move_seconds=quote.seconds, move_stamina_cost=quote.stamina_cost,
                              move_control="verified native fort Move")
            self.annotate_decision_frame(frame, "fort_move_commander", commander=commander, base=survey["base"],
                                         seconds=survey.get("move_seconds"), stamina_cost=survey.get("move_stamina_cost"))
            if fort is not None and quote is not None:
                if getattr(driver, "observe_origin", None):
                    source = driver.origin(frame, commander)
                    if source is None:
                        survey.pop("move_origin_at", None)
                        survey["move_origin_needed"] = True
                        return
                    started_at = min(started_at, source.observed_at)
                if self.commit_fort_transfer(frame, survey, commander, fort, started_at):
                    survey["move_observation"] = "transfer attempted"
                    self.log(f"{commander}: submitted one native fort Move to {fort.base}; awaiting exact receipt")



    def commit_fort_transfer(self, frame, survey, commander, fort, started_at):
        """Submit the dedicated Move control once after binding proof and persisting intent."""
        driver = self.fort_transfer_driver
        settings = self.plan.get("forts", {})
        if (driver is None or self.observer is None or not settings.get("enabled")
                or self.plan.get("paused") or self.once or not self.is_current_frame(frame)
                or not self.has_fresh_frame() or started_at is None
                or self.journal["pending"] is not None or self.scheduled_work_due()):
            return False
        if (survey.get("origin") != fort.base or survey["base"] != fort.base
                or fort.base in configured_coordinates(settings.get("excluded", []), "forts.excluded")):
            return False
        selected = self.highlighted_army_rows(frame)
        if (len(selected) != 1 or plain(selected[0]["name"]) != plain(commander)
                or not any(self.check_row(selected[0], target)[1] == "" for target in survey["eligible_targets"])):
            return False
        quote = self.r.fort_move_quote(frame, survey["name"], fort.base)
        if not isinstance(quote, FortMoveQuote) or quote.point != FORT_MOVE_CONFIRM or self.cap_reason(quote.stamina_cost):
            return False
        origin = driver.origin(frame, commander)
        binding = tuple(self.binding)
        if (not isinstance(origin, FortMoveOrigin) or origin.evidence != "native named commander base"
                or origin.revision != self.revision or origin.binding != binding
                or plain(origin.commander) != plain(commander)
                or not started_at <= origin.observed_at <= self.last_frame_at
                or not started_at <= fort.observed_at <= self.last_frame_at
                or not self.is_current_frame(frame) or not self.has_fresh_frame()):
            return False

        move = Transfer(commander, origin.base, fort.base, self.revision, binding)
        self.annotate_decision_frame(frame, "fort_transfer_quote", keep_for_phase=True, commander=commander,
                                     origin=move.origin, destination=move.destination,
                                     seconds=quote.seconds, stamina_cost=quote.stamina_cost, point=quote.point)
        preview_frame = self.trace_epoch + self.capture_count
        order_id = self.fort_transfers.begin(move, fort, quote, self.plan.get("session_id"), self.now(),
                                             frame_id=preview_frame)
        if order_id is None:
            return False
        if not self.has_fresh_frame():
            self.fort_transfers.not_invoked(order_id)
            return False
        try:
            self.tap(quote.point, mutation=True, verified_frame=frame)
        except InputNotInvoked:
            self.fort_transfers.not_invoked(order_id)
            raise
        except (OSError, RuntimeError, TimeoutExpired) as error:
            self.log(f"{commander}: native fort Move response unverified ({error})")
            self.retain_decision_evidence("fort-transfer", "Move submission unverified",
                                          first_frame=preview_frame, order_id=order_id)
            return True

        post = None
        try:
            post = self.shot()
            if self.is_current_frame(post):
                self.annotate_decision_frame(post, "fort_transfer_post_input", order_id=order_id)
                self.observe_fort_transfer_receipts(post, retain=False)
        finally:
            reason = ("first native frame after dedicated Move" if self.is_current_frame(post)
                      else "First native readback after Move unavailable")
            self.retain_decision_evidence("fort-transfer", reason, first_frame=preview_frame, order_id=order_id)
        return True

    def observe_fort_transfer_receipts(self, frame, *, retain=True):
        active = self.fort_transfers.active()
        if not active:
            return
        now = self.now()
        frame_id = self.trace_epoch + self.capture_count
        due = [row for row in active if row["state"] == "submission_unverified"
               or self.fort_transfers.observation_at(row) <= now]
        checked_arrival = None
        if (due and self.fort_transfer_driver is not None and frame_id != self.last_fort_receipt_frame
                and self.is_current_frame(frame) and self.has_fresh_frame()):
            self.last_fort_receipt_frame = frame_id
            driver = self.fort_transfer_driver
            observations = tuple(driver.observations(frame, due) or ())
            if not observations and hasattr(driver, "focus_arrival"):
                order = min(due, key=self.fort_transfers.observation_at)
                observed = None
                try:
                    if order["state"] == "submission_unverified" and now < order["due_at"]:
                        observed = driver.focus_departure(frame, order)
                    else:
                        checked_arrival = order["id"]
                        observed = driver.focus_arrival(frame, order)
                except ScreenStalled as error:
                    self.log(str(error))
                except WorkflowRecheck:
                    self.fort_transfers.expire(self.now(), checked_arrival=checked_arrival)
                    raise
                if self.is_current_frame(observed):
                    frame = observed
                    frame_id = self.trace_epoch + self.capture_count
                    self.last_fort_receipt_frame = frame_id
                    observations = tuple(driver.observations(frame, (order,)) or ())
            observed_at = self.last_frame_at
            if self.is_current_frame(frame):
                by_commander = {}
                for proof in observations:
                    if (isinstance(proof, TransferObservation) and proof.observed_at == observed_at
                            and proof.binding == tuple(self.binding)):
                        by_commander.setdefault(normalized(proof.commander), []).append(proof)
                receipts, conflicts = [], {}
                for proof, *duplicates in by_commander.values():
                    if any(other != proof for other in duplicates):
                        conflicts[proof.commander] = [item.state for item in (proof, *duplicates)]
                    elif self.fort_transfers.observe(proof, self.now(), 1.5, frame_id=frame_id):
                        if proof.state == "stationed":
                            self.fort_search_retry.pop(proof.destination, None)
                        receipts.append({"commander": proof.commander, "state": proof.state, "origin": proof.origin,
                                         "destination": proof.destination, "remaining_seconds": proof.remaining_seconds,
                                         "evidence": proof.evidence})
                if receipts or conflicts:
                    self.annotate_decision_frame(frame, "fort_transfer_readback", receipts=receipts, conflicts=conflicts)
                    if retain:
                        slot, reason = (("fort-transfer-receipt", "matched native fort transfer") if receipts else
                                        ("fort-transfer-conflict", "conflicting native transfer receipts"))
                        self.retain_decision_evidence(slot, reason, current_only=True)
        self.fort_transfers.expire(self.now(), checked_arrival=checked_arrival)

    def nap_until_work(self, seconds):
        due = [value for value in (self.next_maintenance_check, self.next_report_at(), self.next_fort_observation())
               if value is not None]
        if due:
            seconds = min(seconds, max(0, min(due) - self.now()))
        now = self.monotonic()
        retry_at = min((self.fort_search_retry[base] for base in self.ready_fort_sweep_bases(include_deferred=True)
                        if self.fort_search_retry.get(base, 0) > now), default=float("inf"))
        seconds = min(seconds, retry_at - now, max(0, self.workflow_check_at() - now))
        return self.nap(seconds)

    def workflow_check_at(self):
        latest = self.last_game_input
        phase = self.watch_phase
        if phase and not self.workflow_recovering and (self.run_context or {}).get("mode") == "continuous":
            while phase["parent"] is not None:
                phase = phase["parent"]
            latest = min(latest, phase["progress_at"])
        return max(latest, self.last_workflow_check) + 10

    def refresh_stalled_workflow(self, frame=None, *, force=False, fresh_capture=False):
        """Wake the scheduler from a long idle without issuing an input to test readiness."""
        started = self.monotonic()
        if not force and started < self.workflow_check_at():
            return False
        started_at = self.now()
        self.last_workflow_check = started
        self.observe_event("workflow_check_started", at=started_at, frame=None)
        self.action_allowed()
        if fresh_capture:
            frame = self.shot()
        elif not self.is_current_frame(frame):
            frame = self.last_im if self.has_fresh_frame() else self.shot()
        scene = self.search_scene(frame)
        self.observe_scene(frame, scene)
        self.observe_march_rail_due()
        self.observe_event("workflow_refresh", scene=scene, started_at=started_at,
                           elapsed_ms=round((self.monotonic() - started) * 1000, 3),
                           reason="ten seconds without input or verified progress")
        return True

    def recover_stalled_workflow(self, *, refresh=False):
        """Resume at the next verified search result or recover known navigation."""
        self.workflow_recovering = True
        try:
            observing_edge = self.navigation_edge is not None
            if refresh:
                self.refresh_stalled_workflow(force=True, fresh_capture=observing_edge)
                frame = self.last_im
            else:
                frame = self.last_im if not observing_edge and self.has_fresh_frame() else self.shot()
            if observing_edge:
                return self.recover_native_map(frame, preserve_search=True) is not None
            scene = self.search_scene(frame)
            if scene == "search" and not self.r.army_order_footer_visible(frame):
                level, origin, index, count = self.r.panel(frame)
                rules = self.rules()
                if (rules and count and index and level is not None and 1 <= index <= count
                        and self.local_scope_allows(origin) and self.can_inspect_sweeps()
                        and min(rule["min_level"] for rule in rules) <= level <= max(rule["max_level"] for rule in rules)
                        and not self.scheduled_work_due()):
                    before = level, origin, index, count
                    if index == count == 1:
                        self.unreadable_search_targets[before] = self.now()
                        return True
                    advanced = self.search_once(before, same_count=True)
                    after = self.r.panel(advanced) if advanced is not None else None
                    if after and after[:2] == before[:2] and after != before and after[2] and after[3]:
                        self.workflow_search_result = after
                        self.observe_event("progress", verified=True, id=f"search-recovery:{after}",
                                           reason="native Search advanced after a stalled workflow")
                    elif after != (level, origin, 0, 0):
                        self.unreadable_search_targets[before] = self.now()
                        self.log("Native Search did not advance during recovery; deferring this result")
                return True
            if scene == "map" and not self.r.army_order_footer_visible(frame):
                return True
            driver = self.maintenance_driver
            recover = getattr(driver, "recover_to_sweep", None)
            if recover is not None and recover():
                return True
            if getattr(driver, "shares_navigation_recovery", False) is True:
                return False
            if getattr(self.r, "navigation_view", None) is not None:
                frame = self.last_im if self.has_fresh_frame() else self.shot()
                return self.recover_native_map(frame, preserve_search=True) is not None
            return self.to_map() is not None
        finally:
            self.workflow_recovering = False

    def cycle(self):
        self.reload()
        if self.plan_error or self.plan.get("paused"):
            self.report("invalid plan; paused" if self.plan_error else "paused")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self._sleep(3)
            return
        if self.maintenance.pending and self.maintenance.pending["binding"] != self.binding:
            self.report("pending maintenance belongs to another emulator")
            self.finished_once, self.exit_code = True, 1
            return
        if self.navigation_edge is not None:
            raise WorkflowRecheck("waiting for the game to finish navigation")
        self.refresh_stalled_workflow()
        pending = self.journal["pending"]
        if pending is not None:
            self.reconcile_dispatch(pending, isolate=not self.once)
            return
        marches = self.journal["marches"]
        must_wait = False
        if any(march["binding"] != self.binding for march in marches):
            self.report("confirmed marches belong to another emulator")
            self.finished_once, self.exit_code = True, 1
            return
        if marches:
            self.observe_march_rail_due()
            marches = self.journal["marches"]
            next_order = min(marches, key=self.report_due_at)
            quick = not self.once and self.concurrency() != 1
            if self.check_observed_reports(marches, quick=quick, focus_due=True) or self.check_due_report(next_order, quick=quick):
                self.report("battle verified")
                return
            must_wait = not self.can_inspect_sweeps() or self.once
        frame = self.shot() if self.fort_receipt_due() and not self.has_fresh_frame() else self.last_im
        self.observe_fort_transfer_receipts(frame)
        if self.observe_unqualified_recall_offer():
            return
        recall = self.plan.get("recall_speedups", {})
        if (recall.get("enabled") and recall.get("instant") and not self.maintenance.pending
                and self.maintenance_driver and "recall_speedup" in self.maintenance_driver.kinds):
            from maintenance import recall_rules

            session_id = self.plan.get("session_id")
            if any(recall_rules(recall, order["commander"])["instant"]
                   and not self.maintenance.unresolved_for("recall_speedup", subject, return_job=return_job_identity(order))
                   and self.now() >= self.maintenance.next_check(session_id, self.revision, "recall_speedup", subject).get("at", 0)
                   for subject, order in self.current_return_orders().items()):
                if self.idle_maintenance(only="recall_speedup"):
                    return
        self.start_session()
        self.restore_search()
        limit = self.cap_reason()
        if limit:
            self.next_maintenance_check = None
        if must_wait or (limit and marches):
            if not limit and self.idle_maintenance():
                return
            next_check = self.next_report_at()
            wait_seconds = max(0, next_check - self.now()) if next_check is not None else 30
            state = limit or "waiting for confirmed marches"
            self.report(f"{state}; next completion observation in {wait_seconds:.0f}s" if next_check is not None else
                        f"{state}; exact battle receipt unavailable", sweep_block=state)
            if next_check is None or ((self.once or limit) and self.now() > next_order["eta_at"] + 120):
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap_until_work(max(1, min(30, wait_seconds)))
            return
        if limit:
            self.report(limit)
            self.finished_once = True
            return
        if self.requires_troop_composition() and "refill" in self.maintenance_kinds()[1]:
            if self.idle_maintenance():
                return
            self.report("sweep waiting for verified troop composition; other configured maintenance can run")
            self.nap_until_work(15)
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
            if self.idle_maintenance():
                return
            self.report("waiting for a plan")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap_until_work(15)
            return

        if self.local_home is not None:
            self.choose_sweep_base(max(rule["max_level"] for rule in rules))
        if (self.sweep_fort_base is None and self.monotonic() < self.empty_search_due_at
                and not self.wake_for_native_search()):
            if self.observe_forts_when_idle() or self.idle_maintenance():
                return
            if self.state != EMPTY_SEARCH_STATUS:
                self.report(EMPTY_SEARCH_STATUS, sweep_block=EMPTY_SEARCH_STATUS)
            self.wait_after_search(max(0, self.empty_search_due_at - self.monotonic()))
            return

        if (not self.once and self.sweep_fort_base is None and self.fort_catalog and self.workflow_search_result is None
                and self.observe_forts_when_idle(continue_only=True)):
            return

        if self.home_coordinates is None:
            upper = max(rule["max_level"] for rule in rules)
            with self.watch_screen("home search origin", 14):
                if self.local_home is None:
                    opened = self.open_home_search(upper)
                    issue = self.home_search_issue
                else:
                    opened = self.open_local_search(upper, home=self.local_home, owner=self.local_owner, reanchor=True)
                    issue = self.local_search_issue
                if opened is None:
                    reason = issue or "home search origin could not be verified"
                    self.report(reason, sweep_block=reason)
                    if self.maintenance.pending and self.idle_maintenance():
                        return
                    self.nap_until_work(15)
                    return
        self.search_issue = None
        self.search_remaining = None
        self.search_power_rejected_level = None
        self.search_observed_empty = self.search_observed_results = False
        orders_unverified = False
        self.report("looking for a mob")
        for mob in self.candidates(rules):
            if self.scheduled_work_due():
                self.report("scheduled work due; yielding target search")
                return
            try:
                with self.watch_screen("army selection", 18, failed_evidence=("dispatch-refused", {"mob": mob})):
                    outcome = self.try_send(mob)
                    if outcome in ("error", "unreadable"):
                        self.retain_decision_evidence("dispatch-refused", outcome, mob=mob)
            except ObserverUnavailable:
                raise
            except (ScreenStalled, InputNotInvoked) as error:
                if self.journal["pending"] is not None:
                    raise
                if isinstance(error, InputNotInvoked):
                    self.action_allowed()
                self.log(str(error))
                try:
                    with self.watch_screen("close timed-out army preview", 10):
                        frame = self.last_im if self.is_current_frame(self.last_im) else self.shot()
                        if self.is_army_screen(frame):
                            settled = self.leave_army_search(frame)
                        elif self.search_scene(frame) in ("map", "search") and not self.r.army_order_footer_visible(frame):
                            settled = frame
                        else:
                            settled = self.wait_for_search_surface()
                except ScreenStalled:
                    settled = None
                if settled is None:
                    raise ScreenStalled(f"{error}; search surface recovery unverified") from error
                outcome = "unreadable"
            if outcome == "pending":
                self.mark_idle(False)
                self.report("awaiting a matching battle report")
                self.save_search()
                return
            if outcome == "maintenance":
                try:
                    with self.watch_screen("leave army for refill", 6):
                        settled = self.leave_army_search(self.last_im)
                except ScreenStalled:
                    settled = None
                if settled is None:
                    raise ScreenStalled("search surface not verified after leaving the army screen for refill")
                self.report("qualified commander awaiting refill inspection")
                if not self.idle_maintenance():
                    self.nap_until_work(2)
                return
            if self.stop_now():
                return
            if outcome == "busy" and not self.once and not self.can_inspect_sweeps():
                self.hold(mob)
                return
            orders_unverified |= outcome in ("unreadable", "error")
            if outcome == "defender over limit":
                self.search_power_rejected_level = mob[0]
            # Travel is specific to the armies observed on this attempt. The current search
            # already deduplicates coordinates, and the next pass can have different armies.
            if outcome not in ("range", "far"):
                self.used[mob[1]] = self.now() + (120 if outcome in ("skip", "defender over limit") else 60)
            self.mark_idle(True)
            self.report()
        self.save_search()
        if self.scheduled_work_due():
            self.report("scheduled work due; yielding target search")
            return
        if orders_unverified:
            status = "target or army preview could not be verified"
            if self.search_issue:
                status = f"{status}. {self.search_issue}"
        elif self.search_issue:
            status = self.search_issue
        elif self.search_observed_results:
            status = "search results exhausted without an eligible sweep"
        elif self.search_observed_empty:
            status = EMPTY_SEARCH_STATUS
            if not self.once and not self.search_remaining and self.sweep_fort_base is None:
                self.empty_search_due_at = self.monotonic() + SEARCH_RETRY_SECONDS
        else:
            status = "no eligible search verified for this plan"
        if self.search_remaining:
            status = f"{status}. {self.search_remaining} search results unexamined"
        self.log(status)
        self.report(status, sweep_block=status)
        if self.once:
            self.finished_once, self.exit_code = True, 1
        elif self.sweep_fort_base is not None:
            self.fort_search_retry[self.sweep_fort_base] = self.monotonic() + SEARCH_RETRY_SECONDS
            self.set_sweep_fort_base(None)
        else:
            local_targets_depleted = (not self.search_issue
                                      and (self.search_observed_empty or self.search_observed_results))
            local_query_unresolved = self.search_issue is not None and not self.search_observed_results
            if (not self.search_remaining and not orders_unverified
                    and (local_targets_depleted or local_query_unresolved) and self.observe_forts_when_idle()):
                return
            if not self.idle_maintenance():
                delay = (max(0, self.empty_search_due_at - self.monotonic()) if status == EMPTY_SEARCH_STATUS
                         else SEARCH_RETRY_SECONDS)
                self.wait_after_search(delay)

    def wake_for_native_search(self):
        """Accept a fresh result cursor even while an earlier empty query is deferred."""
        if self.monotonic() >= self.empty_search_due_at or not self.has_fresh_frame():
            return False
        frame = self.last_im
        if self.search_scene(frame) != "search" or self.r.army_order_footer_visible(frame):
            return False
        scope = self.r.panel(frame)
        level, origin, index, count = scope
        if (type(index) is not int or type(count) is not int or not 1 <= index <= count or level is None
                or not self.local_scope_allows(origin)
                or not any(rule["min_level"] <= level <= rule["max_level"] for rule in self.rules())):
            return False
        self.workflow_search_result = scope
        self.empty_search_due_at = 0.0
        for key in tuple(self.empty_search_scopes):
            if key[0] == origin and key[1] >= level:
                del self.empty_search_scopes[key]
        return True

    def wait_after_search(self, seconds):
        """Observe active sweeps while honoring the native search retry delay."""
        retry_at = self.monotonic() + seconds
        while (remaining := retry_at - self.monotonic()) > 0:
            if self.nap_until_work(remaining):
                return
            if self.monotonic() >= retry_at or self.fort_receipt_due() or self.ready_fort_sweep_bases():
                return
            now = self.now()
            if self.next_maintenance_check is not None and now >= self.next_maintenance_check:
                return
            refreshed = self.refresh_stalled_workflow()
            now = self.now()
            due = [order for order in self.journal["marches"] if self.report_due_at(order) <= now]
            if refreshed and not due and self.scheduled_work_due():
                return
            for order in due:
                if self.check_due_report(order, quick=self.concurrency() != 1):
                    return
            if self.wake_for_native_search():
                return
            catalog = self.fort_catalog
            if (refreshed and self.plan.get("forts", {}).get("enabled") and self.observer and catalog
                    and catalog["revision"] == self.revision and self.unsurveyed_owned_forts(catalog)
                    and self.deferred_maintenance_at(12) is None):
                return

    def matching_active_march(self, im, pending):
        matches = [observation for observation in self.r.observed_sweeping_marches(im)
                   if normalized(observation["commander"]) == normalized(pending["commander"])
                   and observation["coordinates"] == pending["coordinates"]
                   and 0 < observation["remaining_seconds"] <= pending["march_seconds"] + 10]
        if len(matches) != 1:
            return None
        if not pending.get("fort_station_id"):
            return matches[0]
        read_route = getattr(self.r, "focused_march_route", None)
        route = read_route(im) if read_route else None
        if (not route or normalized(route["commander"]) != normalized(pending["commander"])
                or route["source"] != pending["home"] or route["destination"] != pending["coordinates"]):
            return None
        return {**matches[0], "verified_departure_base": route["source"]}

    def confirm_active_march(self, pending):
        """Release a pending slot only after the exact movement is positively identified."""
        if (pending != self.journal["pending"] or pending["binding"] != self.binding
                or occupied(self.journal["marches"], pending["commander"], pending["coordinates"])):
            return False
        recent_dispatch_frame = self.has_fresh_frame() and self.last_frame_at >= pending["attempted_at"]
        frame = self.last_im if recent_dispatch_frame else self.shot()
        if not self.is_current_frame(frame):
            return False
        if self.r.army_order_footer_visible(frame):
            if self.outbound_settle_order == pending["attempted_at"]:
                return False
            self.outbound_settle_order = pending["attempted_at"]
            frame = self.wait_for_search_surface(limit=3)
            if not self.is_current_frame(frame):
                return False
        observation = self.matching_active_march(frame, pending)
        scene = self.r.screen(frame) if observation is None else None
        if scene in ("reports", "search", "other search"):
            frame = self.leave_known_screen(frame)
            if not self.is_current_frame(frame):
                return False
            observation = self.matching_active_march(frame, pending)
            scene = self.r.screen(frame) if observation is None else None
        if scene == "map":
            shortcuts = getattr(self.r, "active_march_shortcuts", None)
            if shortcuts is not None:
                previous = self.r.focused_march(frame)
                focused = previous
                unassigned = getattr(self.r, "unassigned_march_shortcuts", None)
                prioritized = getattr(self.r, "prioritized_march_shortcuts", None)
                read_portrait = getattr(self.r, "march_shortcut_portrait", None)
                match_portrait = getattr(self.r, "matching_return_shortcut", None)
                countdowns = getattr(self.r, "march_shortcut_countdowns", None)
                known_orders = self.current_return_orders() if unassigned else {}
                known_orders.update({normalized(march["commander"]): march for march in self.journal["marches"]
                                     if march.get("binding") == self.binding})
                known_portraits = [march["shortcut_portrait"] for name, march in known_orders.items()
                                   if name != normalized(pending["commander"]) and march.get("shortcut_portrait") is not None]

                def is_expected(focus):
                    return (focus is not None and normalized(focus["commander"]) == normalized(pending["commander"])
                            and focus["coordinates"] == pending["coordinates"])

                def changed_focus(view):
                    nonlocal focused, observation
                    focused = self.r.focused_march(view)
                    if not focused:
                        return False
                    if is_expected(focused):
                        observation = self.matching_active_march(view, pending)
                        return observation is not None
                    return focused != previous

                attempt = pending["attempted_at"]
                if self.outbound_inspection[0] != attempt:
                    self.outbound_inspection = (attempt, [])
                tried = self.outbound_inspection[1]
                baseline = pending.get("pre_march_portraits")
                read_rail = getattr(self.r, "march_rail", None)
                latest = pending["march_seconds"] + 10
                refreshed_rail = False
                while True:
                    if baseline is not None and read_rail is not None:
                        rail = read_rail(frame)
                        rows = [y for y, seconds, portrait in rail if seconds <= latest and portrait is not None
                                and not any(Reader.same_march_portrait(portrait, known)
                                            for known in (*baseline, *known_portraits))]
                        portraits = {y: portrait for y, _, portrait in rail}
                        expiries = {y: self.frame_received_at + seconds for y, seconds, _ in rail}
                    else:
                        if unassigned is not None:
                            rows = unassigned(frame, latest, known_portraits)
                        else:
                            rows = prioritized(frame, latest, known_portraits) if prioritized else shortcuts(frame, latest)
                            known_rows = {match_portrait(frame, portrait) for portrait in known_portraits} if match_portrait else set()
                            rows = [y for y in rows if y not in known_rows]
                        portraits = {}
                        expiries = {y: self.frame_received_at + seconds for y, seconds in countdowns(frame)} if countdowns else {}
                    tried_rows = []
                    ambiguous_rows = set()
                    for earlier_y, portrait, expiry in tried:
                        moved = match_portrait(frame, portrait) if match_portrait and portrait is not None else None
                        if moved is not None:
                            tried_rows.append(moved)
                        elif expiry is not None and expiries:
                            # The timer can rule out an inspection for now. Only the focused route can confirm it.
                            ambiguous_rows.update(y for y, observed in expiries.items()
                                                  if abs(observed - expiry) <= MARCH_SHORTCUT_TIMER_TOLERANCE)
                        else:
                            tried_rows.append(earlier_y)
                    eligible = [y for y in rows if all(abs(y - old) > MARCH_SHORTCUT_ROW_TOLERANCE for old in tried_rows)]
                    candidates = [candidate for candidate in eligible if candidate not in ambiguous_rows]
                    identify_one = unassigned is not None or (baseline is not None and read_rail is not None)
                    if identify_one and len(candidates) != 1:
                        if not refreshed_rail:
                            refreshed_rail = True
                            frame = self.shot()
                            if not self.is_current_frame(frame):
                                return False
                            observation = self.matching_active_march(frame, pending)
                            if observation is not None or self.r.screen(frame) != "map":
                                break
                            previous = self.r.focused_march(frame)
                            continue
                        self.log("No unique unassigned march shortcut; awaiting an exact completion")
                        self.outbound_report_fallback = pending["attempted_at"]
                        break
                    y = candidates[0] if candidates else None
                    if y is None:
                        if eligible and not refreshed_rail:
                            refreshed_rail = True
                            frame = self.shot()
                            observation = self.matching_active_march(frame, pending)
                            if observation is not None or self.r.screen(frame) != "map":
                                break
                            previous = self.r.focused_march(frame)
                            continue
                        if eligible:
                            self.log("March shortcut identities remain ambiguous after re-observation; awaiting the exact battle report")
                            self.outbound_report_fallback = pending["attempted_at"]
                        break
                    portrait = portraits.get(y)
                    if portrait is None and read_portrait:
                        portrait = read_portrait(frame, y)
                    tried.append((y, portrait, expiries.get(y)))
                    self.tap(pt(58, y), verified_frame=frame)
                    view = self.wait_for(changed_focus, limit=2.5)
                    frame = view if view is not None else self.last_im
                    if not self.is_current_frame(frame):
                        return False
                    if observation is not None:
                        break
                    if identify_one:
                        self.log("Unassigned shortcut did not prove the new march; awaiting an exact completion")
                        self.outbound_report_fallback = pending["attempted_at"]
                        break
                    if is_expected(focused) or (view is None and self.r.screen(frame) != "map"):
                        break
                    previous = focused
        if observation is None:
            return False
        self.action_allowed()
        now = self.now()
        march = {**pending, "eta_at": now + observation["remaining_seconds"]}
        if pending.get("fort_station_id"):
            march.update(verified_departure_base=observation["verified_departure_base"],
                         departure_frame_id=self.trace_epoch + self.capture_count)
            self.annotate_decision_frame(frame, "fort_sweep_departure", keep_for_phase=True,
                                         commander=pending["commander"], base=march["verified_departure_base"],
                                         destination=pending["coordinates"], fort_station_id=pending["fort_station_id"])
        read_badge = getattr(self.r, "report_badge", None)
        if march.get("report_badge_before") is None and read_badge:
            badge = read_badge(frame)
            if badge is not None:
                march["report_badge_before"] = badge
        identify = getattr(self.r, "outbound_shortcut_portrait", None)
        if identify:
            portrait = identify(frame, observation["remaining_seconds"])
            if portrait is not None:
                march["shortcut_portrait"] = portrait
        marches = [*self.journal["marches"], march]
        session_id = pending.get("session_id")
        sessions = deepcopy(self.journal["sessions"])
        if session_id in sessions:
            session = sessions[session_id]
            live = sum(march.get("session_id") == session_id for march in outbound_marches(marches, now))
            session["peak_concurrent"] = max(session.get("peak_concurrent", 0), live)
        self.save_journal(None, self.journal["receipts"], sessions, marches)
        self.observe_event("progress", verified=True, id=f"outbound:{pending['attempted_at']}",
                           reason="matched outbound commander, target and timer")
        self.observe_event("readiness", verified=True, eligible_count=0)
        return True

    def isolate_unconfirmed_dispatch(self, pending):
        """On a settled sweep surface, reserve only the ambiguous army and target."""
        frame = self.last_im if self.has_fresh_frame() else self.shot()
        if (pending != self.journal["pending"] or not self.is_current_frame(frame)
                or self.search_scene(frame) not in ("map", "search")
                or self.r.army_order_footer_visible(frame)):
            return False
        self.action_allowed()
        reserved = {**pending, "dispatch_unverified": True,
                    "eta_at": pending["attempted_at"] + pending["march_seconds"]}
        self.save_journal(None, self.journal["receipts"], marches=[*self.journal["marches"], reserved])
        self.report(f"Dispatch unconfirmed for {pending['commander']}; other commanders can sweep")
        return True

    def reconcile_dispatch(self, pending, *, isolate=False):
        if pending.get("binding") != self.binding:
            self.report("pending dispatch belongs to another emulator")
            if self.once:
                self.finished_once, self.exit_code = True, 1
            else:
                self.nap(15)
            return
        age = self.now() - pending["attempted_at"]
        quick = not self.once and self.concurrency() != 1 and age < pending["march_seconds"] + 120
        related = [march for march in self.journal["marches"] if march["binding"] == self.binding]
        if self.check_observed_reports(related, quick=quick):
            self.report("battle verified")
            return
        if (self.concurrency() != 1 and age < min(120, pending["march_seconds"])
                and self.outbound_report_fallback != pending["attempted_at"]):
            try:
                with self.watch_screen("outbound confirmation", 12,
                                       failed_evidence=("outbound-refused", {"order": pending})):
                    if self.confirm_active_march(pending):
                        self.report("march independently verified")
                        return
                    self.retain_decision_evidence("outbound-refused", "exact outgoing march not found", order=pending)
            except ScreenStalled:
                self.outbound_report_fallback = pending["attempted_at"]
                self.log("Outbound view time limit reached; awaiting the exact battle report")
        next_order = min([pending, *related], key=self.report_due_at)
        if (self.check_observed_reports([pending, *related], quick=quick, focus_due=True)
                or self.check_due_report(next_order, quick=quick)):
            self.report("battle verified")
            return
        if self.journal["pending"] != pending:
            return
        if isolate and self.isolate_unconfirmed_dispatch(pending):
            return
        stale = age > pending["march_seconds"] + 120
        next_check = max(0, self.report_due_at(next_order) - self.now())
        self.report("dispatch unverified; further sends blocked" if stale else
                    f"awaiting verified sweep completion; next observation in {next_check:.0f}s")
        if stale:
            self.finished_once, self.exit_code = True, 1
        else:
            self.nap(max(1, min(30 if stale else 10, next_check)))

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
        frame = self.to_map()
        if frame is None:
            return
        marches = self.journal["marches"]
        if self.check_observed_reports(marches, quick=self.concurrency() != 1, focus_due=True):
            self.report("battle verified; refreshing army availability")
            return
        if self.idle_maintenance():
            return
        now = self.now()
        next_report = min((self.report_due_at(march) for march in marches), default=now + 10)
        seconds = max(0, min(10, next_report - now))
        self.report(f"target ready; no eligible army, next check in {seconds:.0f}s",
                    sweep_block="No eligible army on the last confirmed target check")
        self.nap_until_work(seconds)

    def heal_once(self):
        return self.maintenance_once("heal")

    def recover_expired_dispatch(self, owner, home):
        """Release an expired intent only after fresh evidence of its army in town."""
        from maintenance_live import GameMaintenance

        self.reload()
        self.action_allowed()
        pending = self.journal["pending"]
        session_id = self.plan.get("session_id")
        session = self.session()
        if (not pending or not self.observer or not session or self.maintenance.pending
                or pending.get("binding") != self.binding or pending.get("session_id") != session_id
                or pending.get("home") != list(home) or pending.get("requires_exact_losses")
                or "max_session_losses" in self.plan.get("safety", {})
                or occupied(self.journal["marches"], commander=pending["commander"])
                or type(pending.get("march_seconds")) is not int or pending["march_seconds"] <= 0
                or self.now() < pending["attempted_at"] + 2 * pending["march_seconds"] + 30):
            self.report("expired dispatch recovery requires its original settlement and an elapsed round trip")
            return 1

        driver = self.maintenance_driver
        with self.watch_screen("verify settlement for expired dispatch", 16):
            if (getattr(driver, "opened", None) is None and isinstance(driver, GameMaintenance)
                    and driver.title(driver.frame(), "Army")):
                driver.opened = "Army"
                if not driver.return_to_sweep(self.action_allowed):
                    self.report("expired dispatch retained; could not safely exit Army to verify the settlement")
                    return 1
            if not self.go_anchor("home", owner=owner, expected_home=home):
                self.report("expired dispatch retained; original settlement could not be verified")
                return 1
        self.local_owner = owner
        self.local_home = self.home_coordinates = home
        with self.watch_screen("verify the pending commander in town", 26):
            observation = driver.inspect_in_town_army(pending["commander"])
        if (not observation or observation.get("panel") not in ("army_in_town", "outfit_reserves")
                or normalized(observation["commander"]) != normalized(pending["commander"])
                or driver.opened not in ("Army", "Outfit")):
            self.report("expired dispatch retained; matching in-town army could not be verified")
            return 1
        observed_at = self.last_frame_at
        with self.watch_screen("return to map after expired dispatch recovery", 16):
            if not driver.return_to_sweep(self.action_allowed):
                self.report("expired dispatch retained; map exit could not be verified")
                return 1
        self.action_allowed()
        if self.observer.status()["gap"] is not None:
            raise ObserverUnavailable("Observer evidence incomplete")
        sessions = deepcopy(self.journal["sessions"])
        sessions[session_id].setdefault("unverified_battles", []).append({
            **pending, "outcome": None, "losses": None, "dispatch_unverified": True,
            "own_outfit_observed_at": observed_at,
        })
        self.save_journal(None, self.journal["receipts"], sessions)
        self.report(f"{pending['commander']} verified in town; expired dispatch remains unverified")
        return 0

    def survey_refill(self, commander, stock_troop=None):
        """Gather current named reserve and command evidence with no draft or receipt mutation."""
        self.reload()
        self.action_allowed()
        if (self.journal["pending"] is not None or self.maintenance.pending is not None
                or occupied(self.journal["marches"], commander=commander)
                or roster_status(self.plan, self.commander_reservations(), commander)):
            self.report("refill inspection stopped; commander unavailable or an action needs reconciliation")
            return 1
        driver = self.maintenance_driver
        with self.watch_screen("inspect named Outfit and reserves" if stock_troop else "inspect named Outfit",
                               38 if stock_troop else 22):
            observation = driver.survey_outfit(commander, stock_troop)
        if observation is None:
            self.report("refill inspection stopped; matching Outfit and named reserves could not be verified")
            return 1
        observation["needed"] = ["exact named deployed counts and manual draft quantities",
                                 "matching saved-army and authoritative Barracks reserve change"]
        print(json.dumps(observation, ensure_ascii=True), flush=True)
        if observation["panel"] == "army_auto_confirmation":
            self.report("refill survey stopped at Auto confirmation; the prompt gives no named allocation")
            return 1
        if driver.opened:
            with self.watch_screen("leave inspected Outfit", 12):
                if not driver.return_to_sweep(self.action_allowed):
                    self.report("refill inspection stopped; map exit not verified")
                    return 1
        if stock_troop and not observation["barracks_stock"]:
            self.report(f"Outfit observation verified; exact {stock_troop} Barracks stock unavailable")
            return 3
        self.report("Outfit observation verified; draft controls untouched")
        return 0

    def survey_maintenance(self, kind, commander=None, *, recall_offer=False):
        self.reload()
        self.action_allowed()
        if not self.observer or self.journal["pending"] or self.maintenance.pending:
            self.report("maintenance survey needs an observer and no unresolved mutation")
            return 1
        driver = self.maintenance_driver
        with self.watch_screen(f"observe {kind}", 32 if kind in ("heal", "map") else 16):
            if kind == "map":
                frame = self.to_map()
                if (self.is_current_frame(frame) and self.search_scene(frame) == "map"
                        and self.r.world_map_menu_visible(frame) and not self.r.army_order_footer_visible(frame)):
                    self.report("world map verified; no maintenance or sweep submitted")
                    return 0
                self.report("map recovery stopped; world map could not be verified")
                return 1
            if kind == "heal":
                observation = driver.survey_heal()
            elif kind == "levy":
                observation = driver.inspect_levy()
            elif kind == "levy entry":
                observation = driver.qualify_levy_entry()
            else:
                self.home_coordinates = driver.home[1]
                order = self.current_return_orders().get(normalized(commander))
                if order is None:
                    self.report("recall survey needs a timely return bound to this commander, session and home")
                    return 1
                expected = {"origin": order["coordinates"], "destination": order["home"]}
                inspect = driver.inspect_recall_offer if recall_offer else driver.inspect_recall
                observation = inspect(commander, expected, order.get("shortcut_portrait"))
                if observation is not None:
                    self.annotate_decision_frame(self.last_im, "return_survey", **observation)
                    reason = "native return offer survey" if recall_offer else "exact returning army observed"
                    self.retain_decision_evidence("recall-survey", reason,
                                                  commander=observation["commander"], route=expected)
        self.action_allowed()
        if observation is None:
            self.report(f"{kind} survey stopped; no exact view could be verified")
            return 1
        print(json.dumps(observation, ensure_ascii=True), flush=True)
        if kind == "levy entry":
            self.report("Gold Levy entry attempted once; review native offer or receipt before another levy")
            return 0
        if kind == "heal":
            with self.watch_screen("leave inspected Apothecary", 12):
                if not driver.return_to_sweep(self.action_allowed):
                    self.report("Apothecary survey recorded; map exit could not be verified")
                    return 1
        if kind == "recall" and recall_offer:
            if driver.opened == "return speedup offer":
                with self.watch_screen("leave inspected return offer", 8):
                    if not driver.restore_after_recall_survey():
                        self.report("Return offer survey recorded; map exit could not be verified")
                        return 1
            if observation["panel"] != "return_speedup_offer":
                self.report("Return offer could not be verified")
                return 1
        self.report(f"{kind} view verified; no maintenance action submitted")
        return 0

    def maintenance_once(self, kind):
        self.reload()
        self.action_allowed()
        session_id = self.plan.get("session_id")
        heal = self.plan.get("apothecary", {})
        queues = self.plan.get("training", {}).get("queues", ())
        kinds, unsupported = self.maintenance_kinds()
        if (not self.observer or not session_id or kinds != {kind} or unsupported
                or heal.get("speedups", {}).get("enabled") or (kind == "training" and len(queues) != 1)):
            self.report(f"one {kind} visit needs an observer, a session ID and a plan enabling only {kind}"
                        + (" for one designated queue" if kind == "training" else ""))
            return 1
        subject = queues[0] if kind == "training" else None
        pending = self.maintenance.pending
        if (self.journal["pending"] or self.journal["marches"] or
                (pending and (pending["kind"] != kind or pending["session_id"] != session_id
                              or (subject is not None and pending.get("queue_id") != subject)))):
            self.report(f"cannot start one {kind} visit while earlier game actions are unresolved")
            return 1
        visits_before = len(self.maintenance_visits)
        ledger = self.maintenance.data["sessions"].get(session_id, {})
        trained_before = dict(ledger.get("totals", {}).get("trained", {}))
        try:
            building = "Apothecary" if kind == "heal" else "Barracks"
            with self.watch_screen(f"one {building} visit", 40):
                if self.handle_maintenance():
                    return 1
        except (ScreenStalled, ControlChanged) as error:
            self.report(str(error))
            return 1
        if self.maintenance.pending:
            self.report(f"{kind} awaits an exact receipt")
            return 1
        if len(self.maintenance_visits) > visits_before:
            result = self.maintenance_visits[-1]["checks"][-1]["outcome"]
            self.report(result)
        elif not pending:
            self.report(f"no {kind} check is due")
        if kind == "training":
            totals = self.maintenance.data["sessions"].get(session_id, {}).get("totals", {})
            return 0 if totals.get("trained", {}) != trained_before else 3
        return 0

    def run(self, operation=None):
        incomplete = False
        reader = self.r if isinstance(self.r, Reader) else None
        if reader is not None:
            reader.checkpoint = self.workflow_checkpoint
        try:
            result = (operation or self.run_continuous)()
        finally:
            if reader is not None:
                reader.checkpoint = None
                reader.invalidate()
            if self.decision_evidence:
                self.decision_evidence.close()
                if self.decision_evidence.status()["latest"]:
                    self.report()
            if self.observer:
                observer_closed = self.observer.close()
                incomplete = not observer_closed or self.observer.status()["gap"] is not None
                if incomplete and self.state != "stopped: observer evidence incomplete":
                    self.report("stopped: observer evidence incomplete")
        return 1 if incomplete and result in (0, 3) else result

    def recover_casualties(self, targets):
        self.reload()
        self.action_allowed()
        if self.journal["pending"] or self.journal["marches"] or self.maintenance.pending:
            self.report("casualty recovery requires no unresolved march or maintenance action")
            return 1
        orders = []
        for x, y, timestamp in targets:
            matches = [receipt for receipt in self.journal["receipts"] if receipt["binding"] == self.binding
                       and receipt["coordinates"] == [x, y] and receipt["reported_at"] == timestamp]
            if len(matches) != 1:
                self.report("casualty recovery target has no unique bound receipt")
                return 1
            orders.extend(row for row in matches if row.get("losses") is None)
        for order in sorted(orders, key=lambda row: row["reported_at"], reverse=True):
            if not self.check_reports(order, review=True, review_pages=6):
                self.report(f"exact casualties remain unavailable for {order['commander']}")
                return 1
            self.log(f"Verified archived report casualties for {order['commander']}")
        self.report("requested casualty receipts verified")
        return 0

    def run_continuous(self):
        self.log("Started. Press Ctrl+C here to stop, or set paused to true in plan.json.")
        fails = 0
        while not self.finished_once:
            if self.stop_requested():
                self.report("stopped")
                return 130
            try:
                if self.observer and self.observer.status()["gap"] is not None:
                    raise ObserverUnavailable("Observer evidence incomplete")
                if self.updated():
                    self.report("stopped: RTA source changed; restart from a tested revision")
                    return 1
                self.cycle()
                if self.observer and self.observer.status()["gap"] is not None:
                    raise ObserverUnavailable("Observer evidence incomplete")
                fails = 0
            except ObserverUnavailable as error:
                self.log(str(error))
                self.report("stopped: observer evidence incomplete")
                return 1
            except InputNotInvoked as error:
                self.log(str(error))
                self.report("stopped" if self.stop_requested() else f"input stopped before submission: {error}")
                return 130 if self.stop_requested() else 1
            except ControlChanged:
                if self.stop_requested():
                    self.report("stopped")
                    return 130
                self.report("plan paused or changed")
                if self.once:
                    return 1
            except (WorkflowRecheck, ScreenStalled) as error:
                self.log(str(error))
                self.report(f"recovering: {error}")
                try:
                    with self.watch_screen("workflow recovery", 16):
                        recovered = self.recover_stalled_workflow(refresh=isinstance(error, WorkflowRecheck))
                except ObserverUnavailable as error:
                    self.log(str(error))
                    self.report("stopped: observer evidence incomplete")
                    return 1
                except (ScreenStalled, InputNotInvoked):
                    recovered = False
                except ControlChanged:
                    continue
                if not recovered and not self.once and self.navigation_edge is not None:
                    self.report(f"waiting for a verified navigation result: {error}")
                    self.nap(10)
                    continue
                if self.once or not recovered:
                    reason = "one-sweep attempt ended" if recovered else "no safe map or Search control verified"
                    self.report(f"stopped: {error}; {reason}")
                    return 1
                # A valid native successor should go straight to the scheduler.
                if self.workflow_search_result is None:
                    self.nap_until_work(1)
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

    def run_local(self, owner, home):
        self.reload()
        self.action_allowed()
        if not self.rules():
            self.report("local sweep start requires configured commanders")
            return 1
        pending_maintenance = self.maintenance.pending
        if pending_maintenance and pending_maintenance["binding"] != self.binding:
            self.report("pending maintenance belongs to another emulator")
            return 1
        self.local_owner = owner
        orders = [order for order in [self.journal["pending"], *self.journal["marches"]] if order]
        if orders:
            session_id = self.plan.get("session_id")
            pending = self.journal["pending"]
            if (any(not self.sweep_order_matches_base(order, home) for order in orders)
                    or (pending and pending.get("session_id") != session_id)):
                self.report("existing sweeps belong to a different settlement or have an unresolved dispatch")
                return 1
            if not pending_maintenance and any(order.get("session_id") != session_id for order in orders):
                resumed = any(receipt.get("session_id") == session_id and receipt.get("home") == list(home)
                              and receipt["binding"] == self.binding for receipt in self.journal["receipts"])
                frame = self.shot() if resumed else None
                if resumed and self.r.centered_settlement_owner(frame, owner):
                    with self.watch_screen("verify settlement before a new session", 15):
                        scene = self.search_scene(frame)
                        kind, point = self.r.map_selection(frame) if scene == "map" else (None, None)
                        radius = self.plan.get("local_search_radius", 0)
                        nearby_land = (point,) if kind == "land" and point is not None and (
                            (point[0] - home[0]) ** 2 + (point[1] - home[1]) ** 2 <= radius ** 2) else ()
                        upper = max(rule["max_level"] for rule in self.rules())
                        if self.open_local_search(upper, home=home, owner=owner, known_land=nearby_land) is None:
                            self.report(self.local_search_issue)
                            return 1
                else:
                    frame = self.to_map()
                    with self.watch_screen("verify settlement before a new session", 15):
                        if frame is None or not self.go_anchor("home", owner=owner, expected_home=home, frame=frame):
                            self.report("could not verify the settlement for a fresh sweep session")
                            return 1
            self.local_home = self.home_coordinates = home
            return self.run_continuous()
        if pending_maintenance:
            self.local_home = home
            return self.run_continuous()
        self.local_home = home
        upper = max(rule["max_level"] for rule in self.rules())
        try:
            if self.fort_transfer_driver is not None and self.fort_receipt_due():
                self.observe_fort_transfer_receipts(self.shot())
            if self.ready_fort_sweep_bases():
                self.choose_sweep_base(upper)
                if self.sweep_fort_base is not None:
                    self.home_coordinates = home
                    return self.run_continuous()
            with self.watch_screen("local Mobs search startup", 16):
                opened = self.open_local_search(upper, home=home, owner=owner, reanchor=True)
        except (ScreenStalled, WorkflowRecheck) as error:
            self.report(str(error))
            return 1
        if opened is None:
            self.report(self.local_search_issue)
            return 1
        return self.run_continuous()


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


def capture_map_evidence(reader, frame, scene):
    if scene == "search":
        panel = reader.panel(frame)
        if panel[0] is None or panel[1] is None:
            raise ValueError("The Mobs search level or origin was not readable")
        return scene, panel
    if scene != "map":
        raise ValueError("The capture checkpoint requires the open world map or Mobs search")
    toolbar = sorted({text for text, _, _ in reader.read(
        frame, 850, 790, 1300, 819, scene=reader.scene_ocr is not None
    ) if text in {"Commander", "Items", "Mathom", "Warband"}})
    if len(toolbar) < 2:
        raise ValueError("The world map toolbar could not be verified")
    selection = reader.map_selection(frame)
    if selection[0] == "unresolved":
        raise ValueError("The selected world map object could not be verified")
    return scene, toolbar, selection


def window_capture_checkpoint(cfg, arguments, verify_runner):
    from capture_transport import check_capture_endpoint, live_screenshot_routes
    from window_capture import WindowViewport, qualify_window_capture
    import subprocess

    helper = P(".tmp/window-capture/window_capture.exe")
    path = P(".tmp/window-capture-checkpoint.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    result = {"run_id": str(time.time_ns()), "state": "running", "phase": "before_navigation",
              "runtime_capture": cfg.get("capture_mode", "png"), "background": "unverified"}
    atomic_json(path, result)
    code = 1
    try:
        verify_runner()
        pin = WindowViewport.from_args(arguments)
        if not os.path.isfile(helper):
            raise ValueError("Build the native helper with native/build_window_capture.ps1 first")
        check_capture_endpoint(cfg.get("adb_serial"), cfg.get("adb_server_port"))
        if cfg.get("capture_mode") != "raw":
            raise ValueError("The window capture checkpoint requires the existing raw capture configuration")
        adb_path = cfg.get("adb_path", "")
        if not os.path.isabs(adb_path) or not os.path.isfile(adb_path) or not cfg.get("package"):
            raise ValueError("The raw configuration must pin an existing ADB executable and the RTW package")
        dev = Device(cfg)
        if (dev.serial != cfg["adb_serial"] or dev.package != cfg["package"]
                or dev.server != ["-P", str(cfg["adb_server_port"])] or not os.path.samefile(dev.adb, adb_path)
                or (cfg.get("display_id") is not None and dev.display != cfg["display_id"])):
            raise ValueError("The connected device does not match the canonical raw configuration")
        reader = Reader(inference_threads=cfg["ocr_threads"] or None, shared_order_ocr=cfg["shared_order_ocr"])
        raw_route, decode_raw = live_screenshot_routes(dev)["raw"]
        size = dev.h, dev.w
        result["native_resolution"] = [dev.w, dev.h]
        result["pinned_hwnd"] = hex(pin.hwnd)
        result["pinned_pid"] = pin.pid
        result["pinned_process_name"] = os.path.basename(pin.process_image)
        result["pinned_window_size"] = [pin.window_width, pin.window_height]
        result["pinned_viewport"] = [pin.x, pin.y, pin.width, pin.height]

        def raw_snapshot():
            image = decode_raw(raw_route(5))
            if image is None or image.shape[:2] != size:
                raise ValueError("The raw reference did not match the pinned Android geometry")
            return image

        def observe(image):
            reader.invalidate()
            frame = recognition_frame(image, cfg.get("ocr_width"))
            return capture_map_evidence(reader, frame, reader.screen(frame))

        result.update(qualify_window_capture(dev, pin, helper, observe, Sweeper.sample_summary,
                                             raw_capture=raw_snapshot, verify_runner=verify_runner))
        result["state"] = "completed"
        code = 0
    except KeyboardInterrupt:
        result["state"] = "interrupted"
        code = 130
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, SystemExit) as error:
        result["state"] = "blocked"
        result["reason"] = str(error)
        if "minimized" in str(error):
            result["minimized"] = True
    atomic_json(path, result)
    print(json.dumps(result, indent=2))
    return code


def run_canonical_window_checkpoint(root, arguments):
    from window_capture import canonical_runner_files, runner_config_signature

    lock_path, config_path = canonical_runner_files(root, HERE)
    with runner_lock(lock_path, existing=True) as lock:
        signature = runner_config_signature(config_path)
        settings = config_path.read_bytes()

        def verify_runner():
            if not os.path.samestat(os.fstat(lock.fileno()), os.stat(lock_path, follow_symlinks=False)):
                raise ValueError("The canonical runner.lock changed during the checkpoint")
            if runner_config_signature(config_path) != signature or config_path.read_bytes() != settings:
                raise ValueError("The canonical raw config.json changed during the checkpoint")

        cfg = {**CONFIG, **validate_config(json.loads(settings.decode("utf-8-sig")))}
        verify_runner()
        return window_capture_checkpoint(cfg, arguments, verify_runner)


def show_status(watch=False):
    previous = None
    while True:
        report = read_object(P("report.json"), {})
        now = time.time()
        marches = report.get("confirmed_marches", [])
        outbound = len(outbound_marches(marches, now))
        overnight = telemetry_lines(HERE)
        snapshot = report, outbound, overnight
        if snapshot != previous:
            state = f"Last recorded run | {report.get('state', 'Unknown state')}" if report else "No local run recorded"
            print(f"{report.get('updated', '')}  {state}")
            if report.get("plan_error"):
                print(f"Plan error: {report['plan_error']}")
            if source := report.get("runner_source"):
                label = source["git_revision"] or source["source_sha256"]
                print(f"Last runner build {label} | effective plan {report.get('effective_plan_revision') or 'unavailable'}")
            if context := report.get("run_context"):
                print("Run context", json.dumps(context, ensure_ascii=False))
            if "effective_plan" in report:
                print("Effective plan", json.dumps(report["effective_plan"], ensure_ascii=False))
            action_lines = tuple(action_status_lines(report))
            if action_lines:
                print()
                print("Action status")
            for line in (*action_lines, *overnight):
                print(line.replace(" · ", " | "))
            session = report.get("verified_session", {})
            print(f"Verified sweeps: {session.get('completed', 0)}  {session.get('outcomes', {})}")
            for name, value in report.get("premium_from_sweeps", {}).items():
                print(f"{name}: {value['known_total']} verified  ({value['unreadable_receipts']} unreadable reports)")
            for name, army in report.get("sweeping", {}).items():
                print(f"{name}: {army.get('waiting_for') or 'no recorded block'}")
            if report.get("pending_dispatch"):
                pending = report["pending_dispatch"]
                print(f"Awaiting verification: {pending['commander']} at {pending['coordinates']}")
            if marches:
                print(f"Outbound by last verified ETA: {outbound} | retained other orders: {len(marches) - outbound}")
            maintenance = report.get("maintenance", {})
            levy = maintenance.get("levy", {})
            if levy.get("status") and levy["status"] != "disabled":
                print(f"Gold Levy  {levy['status']}")
                if levy.get("claims") is not None:
                    print(f"Verified levies  {levy['claims']:,} claims, {levy['gold']:,} gold, "
                          f"{levy['gems_spent']:,} gems spent")
            if pending := maintenance.get("pending"):
                subject = pending.get("commander") or pending.get("queue_id")
                print(f"Maintenance awaiting verification: {pending['kind']} ({subject})")
            for kind, checks in maintenance.get("scheduled_checks", {}).items():
                for subject, check in checks.items():
                    remaining = max(0, check["at"] - now)
                    label = f"{kind} ({subject})" if subject else kind
                    print(f"Maintenance {label}: {check['reason']} | next check in {remaining:.0f}s")
            sys.stdout.flush()
            previous = snapshot
        if not watch:
            return 0
        time.sleep(1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="RTA (Rise to Automate) for LOTR: Rise to War.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Read the current Android screen without tapping")
    modes.add_argument("--window-capture-checkpoint", nargs=9,
                       metavar=("HWND", "PID", "IMAGE", "WINDOW_W", "WINDOW_H", "X", "Y", "W", "H"),
                       help="Compare a pinned Windows window to the open raw world map or Mobs search without input")
    parser.add_argument("--window-runner-root", help="Absolute canonical RTW1 mob-sweeper directory for the window checkpoint")
    modes.add_argument("--dry-run", action="store_true", help="Validate the local plan without connecting to Android")
    modes.add_argument("--once", action="store_true", help="Attempt at most one sweep and verify its battle report")
    modes.add_argument("--heal-once", action="store_true", help="Run one observed Apothecary visit from the healing plan")
    modes.add_argument("--train-once", action="store_true", help="Run one observed Barracks visit for a designated queue")
    modes.add_argument("--survey-refill", metavar="COMMANDER",
                       help="Observe one named Outfit without adjusting troops or saving a draft")
    parser.add_argument("--survey-refill-stock", metavar="TROOP",
                        help="Also observe this named Barracks reserve card during the Outfit survey")
    modes.add_argument("--survey-heal", action="store_true",
                       help="Read the Apothecary Select All quote and roster without submitting a treatment")
    modes.add_argument("--survey-levy", action="store_true", help="Observe Gold Levy without claiming it")
    modes.add_argument("--levy-entry-once", action="store_true",
                       help="Record and open the available Gold Levy entry once when a free claim is authorized")
    modes.add_argument("--return-to-map", action="store_true",
                       help="Use verified navigation and stop after reaching the world map")
    modes.add_argument("--recover-expired-dispatch", action="store_true",
                       help="Observe the pending army in town after a full round trip, preserving its unknown outcome")
    modes.add_argument("--survey-recall", metavar="COMMANDER",
                       help="Observe a verified returning army without using a speedup")
    parser.add_argument("--recall-offer", action="store_true",
                        help="With --survey-recall, inspect the native offer without choosing a payment")
    modes.add_argument("--recover-casualties", nargs="+", metavar="X,Y@UTC_EPOCH",
                       help="Verify up to two exact prior battle casualty receipts under the runner lock")
    parser.add_argument("--jpeg-first-order", action="store_true",
                        help="Supervised --once trial of one native JPEG immediately after an army row tap")
    parser.add_argument("--early-report-badge", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--plan-file", help="Use a separate plan for a supervised operation")
    parser.add_argument("--config-file", help="Validate a separate connection settings file with --dry-run")
    parser.add_argument("--maintenance-home", "--heal-home", dest="maintenance_home", nargs=3,
                        metavar=("OWNER", "X", "Y"), help="Verify this settlement before a one-visit maintenance run")
    parser.add_argument("--local-home", nargs=3, metavar=("OWNER", "X", "Y"),
                        help="Start an observed sweep in the configured radius around this settlement")
    modes.add_argument("--status", action="store_true", help="Read local status without connecting to the emulator")
    modes.add_argument("--watch-status", action="store_true", help="Refresh local status without connecting to the emulator")
    modes.add_argument("--inspect-maintenance", action="store_true",
                       help="Read an open maintenance, Outfit, Reinforce or Recall Speed+ screen")
    modes.add_argument("--inspect-battle", action="store_true", help="Read the open battle report or casualty chart without tapping")
    parser.add_argument("--allow-commands", action="store_true", help="Enable legacy commands.json inputs in continuous mode")
    parser.add_argument("--live-maintenance", action="store_true",
                        help="Enable the experimental Apothecary and Barracks adapters in continuous mode")
    parser.add_argument("--expect-revision", help="Require this exact tested Git commit at startup")
    args = parser.parse_args(argv)
    if args.config_file is not None and not args.dry_run:
        parser.error("--config-file requires --dry-run")
    if args.recall_offer and args.survey_recall is None:
        parser.error("--recall-offer requires --survey-recall")
    if args.expect_revision and not re.fullmatch(r"[0-9a-fA-F]{40}", args.expect_revision):
        parser.error("--expect-revision requires a full Git commit SHA")
    if args.jpeg_first_order and (not args.once or os.environ.get("RTW_SWEEPER_OBSERVER") != "1"):
        parser.error("--jpeg-first-order requires --once and RTW_SWEEPER_OBSERVER=1")
    maintenance_once = "heal" if args.heal_once else "training" if args.train_once else None
    survey = ("refill" if args.survey_refill is not None else "recall" if args.survey_recall is not None
              else "heal" if args.survey_heal else "levy" if args.survey_levy else "levy entry" if args.levy_entry_once
              else "map" if args.return_to_map
              else "expired dispatch" if args.recover_expired_dispatch else None)
    if (maintenance_once or survey) and os.environ.get("RTW_SWEEPER_OBSERVER") != "1":
        parser.error("Observed maintenance modes require RTW_SWEEPER_OBSERVER=1")
    maintenance_home = None
    if args.maintenance_home:
        owner, x, y = args.maintenance_home
        if (not (maintenance_once or survey) or not owner.strip()
                or not all(re.fullmatch(r"[0-9]{1,4}", v) for v in (x, y))):
            parser.error("--maintenance-home requires an observed maintenance mode and an owner with map coordinates")
        maintenance_home = (owner, (int(x), int(y)))
    if survey and (not maintenance_home or not args.plan_file
                   or os.path.realpath(args.plan_file) == os.path.realpath(P("plan.json"))):
        parser.error("Maintenance surveys require a verified --maintenance-home and a separate --plan-file")
    if args.recover_expired_dispatch and not args.expect_revision:
        parser.error("--recover-expired-dispatch requires a verified --expect-revision")
    if args.levy_entry_once and not args.expect_revision:
        parser.error("--levy-entry-once requires a verified --expect-revision")
    if survey in ("refill", "recall") and not (args.survey_refill or args.survey_recall or "").strip():
        parser.error("Refill and recall surveys require an exact commander name")
    stock_troop = None
    if args.survey_refill_stock is not None:
        unit = load_test5_catalog().get(troop_key(args.survey_refill_stock))
        if survey != "refill" or unit is None:
            parser.error("--survey-refill-stock requires --survey-refill and a named Test 5 troop")
        stock_troop = unit.name
    local_home = None
    if args.local_home:
        owner, x, y = args.local_home
        if ((not args.dry_run and os.environ.get("RTW_SWEEPER_OBSERVER") != "1") or not args.plan_file
                or not owner.strip() or not all(re.fullmatch(r"[0-9]{1,4}", v) for v in (x, y))):
            parser.error("--local-home requires an observer, a separate plan, and an owner with map coordinates")
        local_home = (owner, (int(x), int(y)))
    recovery_targets = []
    if args.recover_casualties:
        if (os.environ.get("RTW_SWEEPER_OBSERVER") != "1" or not args.plan_file
                or os.path.realpath(args.plan_file) == os.path.realpath(P("plan.json"))):
            parser.error("--recover-casualties requires the observer and a separate --plan-file")
        for target in args.recover_casualties:
            match = re.fullmatch(r"(\d{1,4}),(\d{1,4})@(\d{10})", target)
            if not match:
                parser.error("casualty targets must use X,Y@UTC_EPOCH")
            recovery_targets.append(tuple(map(int, match.groups())))
        if len(recovery_targets) > 2 or len(recovery_targets) != len(set(recovery_targets)):
            parser.error("specify one or two distinct casualty targets")
    if args.plan_file and not (args.dry_run or maintenance_once or survey or recovery_targets or local_home):
        parser.error("--plan-file requires --dry-run, an observed maintenance mode, --recover-casualties, or --local-home")
    if args.train_once and not args.plan_file:
        parser.error("--train-once requires a separate --plan-file")
    if args.train_once and os.path.realpath(args.plan_file) == os.path.realpath(P("plan.json")):
        parser.error("--train-once requires a plan separate from the active sweep plan")
    if bool(args.window_runner_root) != bool(args.window_capture_checkpoint):
        parser.error("--window-capture-checkpoint and --window-runner-root must be supplied together")
    read_only = (args.check or args.dry_run or args.status or args.watch_status or args.inspect_maintenance
                 or args.inspect_battle or args.window_capture_checkpoint)
    if local_home and ((read_only and not args.dry_run) or maintenance_once or survey or recovery_targets
                       or args.allow_commands):
        parser.error("--local-home is for an observed sweep only")
    if args.allow_commands and (args.once or maintenance_once or survey or read_only or recovery_targets):
        parser.error("--allow-commands requires continuous mode")
    if args.live_maintenance and (args.once or maintenance_once or survey or read_only or recovery_targets):
        parser.error("--live-maintenance requires continuous mode")
    try:
        if args.status or args.watch_status:
            return show_status(args.watch_status)
        if args.window_capture_checkpoint:
            return run_canonical_window_checkpoint(args.window_runner_root, args.window_capture_checkpoint)
        if read_only:
            source = verify_startup_source(args.expect_revision)
        if args.dry_run:
            cfg = load_config(args.config_file)
            plan = load_plan(args.plan_file)
            print(f"RTA build {source['git_revision'] or source['source_sha256']} | "
                  f"effective plan {plan_revision(plan)} | config {plan_revision(cfg)}",
                  file=sys.stderr, flush=True)
            print(json.dumps(plan, indent=2))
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
                print("Open a maintenance, Outfit, Reinforce or Recall Speed+ screen first. No input was sent.")
                return 1
            print(json.dumps(observed, indent=2))
            return 0
        if args.check:
            print("Connecting to the emulator for a read-only screen check...", flush=True)
            check(Device(cfg), Reader(), cfg.get("ocr_width"))
            return 0
        if args.jpeg_first_order or recovery_targets:
            from window_capture import canonical_runner_files

            lock_path, _ = canonical_runner_files(HERE, HERE)
        else:
            lock_path = P("runner.lock")
        with runner_lock(lock_path, existing=bool(args.jpeg_first_order or recovery_targets)):
            source = verify_startup_source(args.expect_revision, verify_origin=True)
            plan = load_plan(args.plan_file)
            print(f"RTA build {source['git_revision'] or source['source_sha256']}; "
                  f"effective plan {plan_revision(plan)}", flush=True)
            if survey and plan.get("paused"):
                raise ControlChanged(f"{survey.capitalize()} survey plan is paused")
            if recovery_targets and plan.get("paused"):
                raise ControlChanged("Casualty recovery plan is paused")
            if args.jpeg_first_order:
                from capture_transport import check_capture_endpoint

                cfg = load_config()
                check_capture_endpoint(cfg.get("adb_serial"), cfg.get("adb_server_port"))
                adb = cfg.get("adb_path", "")
                if (cfg.get("capture_mode") != "raw" or not cfg.get("package")
                        or not os.path.isabs(adb) or not os.path.isfile(adb)):
                    raise ValueError("JPEG qualification requires a pinned raw device and game package")
            print("Connecting to the emulator and loading local text recognition...", flush=True)
            dev = Device(cfg)
            if args.jpeg_first_order and (
                not dev.raw_supported or dev.serial != cfg["adb_serial"] or dev.package != cfg["package"]
                or not os.path.samefile(dev.adb, adb)
                or (cfg.get("display_id") is not None and dev.display != cfg["display_id"])
            ):
                raise ValueError("JPEG qualification could not verify the configured raw device")
            reader = Reader(inference_threads=cfg["ocr_threads"] or None, shared_order_ocr=cfg["shared_order_ocr"],
                            fast_report_ocr=True)
            bot = Sweeper(dev, reader, cfg, once=args.once, commands=args.allow_commands)
            bot.source = source
            bot.run_id = os.environ.get("RTA_RUN_ID") or uuid4().hex
            bot.plan, bot.revision = plan, plan_revision(plan)
            bot.run_context = {"checkout": source.get("checkout"), "python": source.get("python"),
                               "mode": maintenance_once or (f"{survey} survey" if survey else
                                                            "casualty recovery" if recovery_targets else
                                                            "one sweep" if args.once else "continuous"),
                               "plan_file": os.path.realpath(args.plan_file or P("plan.json")),
                               "config_file": os.path.realpath(P("config.json")),
                               "config_sha256": plan_revision(cfg), "config": cfg}
            bot.jpeg_first_order = args.jpeg_first_order
            bot.plan_path = args.plan_file
            planned_forts = local_home and not args.once and plan.get("forts", {}).get("enabled")
            if args.live_maintenance or maintenance_once or survey or planned_forts:
                from maintenance_live import GameMaintenance

                if args.live_maintenance or maintenance_once or survey:
                    bot.maintenance_driver = GameMaintenance(bot, pt, BACK, home=maintenance_home or local_home)
                if planned_forts:
                    from fort_live import NativeFortTransfer

                    town = GameMaintenance(bot, pt, BACK, home=local_home)
                    bot.fort_transfer_driver = NativeFortTransfer(bot, town, pt)
            if recovery_targets:
                return bot.run(lambda: bot.recover_casualties(recovery_targets))
            if local_home:
                return bot.run(lambda: bot.run_local(*local_home))
            if maintenance_once:
                return bot.run(lambda: bot.maintenance_once(maintenance_once))
            if survey == "refill":
                return bot.run(lambda: bot.survey_refill(args.survey_refill, stock_troop))
            if args.recover_expired_dispatch:
                return bot.run(lambda: bot.recover_expired_dispatch(*maintenance_home))
            if survey:
                return bot.run(lambda: bot.survey_maintenance(survey, args.survey_recall, recall_offer=args.recall_offer))
            return bot.run()
    except (ControlChanged, OSError, RuntimeError, ValueError) as error:
        print(f"Sweeper stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
