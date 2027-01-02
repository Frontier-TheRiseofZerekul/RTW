"""Maintenance driver using the runner's guarded inputs and current Android frame."""

from decimal import Decimal
import re

import cv2
import numpy as np

from control import InputNotInvoked
from maintenance import (
    allocate_troops, apothecary_due, eligible_treatment, formation_reserve_choices, recall_rules, required_troop_types,
    training_units_remaining, treatment_grain_budget,
)
from maintenance_flow import (
    LEVY_QUEUE, formation_refill_policy, formation_refill_preview, native_refill_enabled, native_refill_limits,
    proposal, return_job_identity,
)
from maintenance_ui import (
    APOTHECARY, POSITIONS, TRAINING_QUEUE_PORTRAITS, align_treatment_page, barracks_card, barracks_scroll_position,
    conscript_queue_troop, gold_slider_thumb, reserve_near, same_treatment_page, training_progress, training_progress_rows, training_quote,
    treatment_command_units, treatment_plus_button, treatment_row_geometry, troop_label,
)
from navigation import conscript_discard
from policy import normalized, troop_counts, troop_key
from troop_catalog import COMMAND_UNITS_PER_POINT, load_test5_catalog


class GameMaintenance:
    kinds = {"heal", "training", "owned_speedup", "refill", "levy", "recall_speedup"}
    native_refill = True
    one_visit_per_cycle = True
    shares_navigation_recovery = True
    unreadable_retry_seconds = 120

    def __init__(self, bot, point, back, *, home=None):
        self.bot, self.point, self.back = bot, point, back
        self.reader = bot.r
        self.prepared = None
        self.opened = None
        self.home = home
        self.treatment_frame = None
        self.treatment_pages = {}
        self.recall_intent = None
        self.training_intent = None
        self.recall_receipt_is_transient = False
        self.refill_read = None

    def text(self, frame, label, box):
        return self.reader.find_text(frame, "^" + label + "$", box)

    def title(self, frame, label):
        found = self.reader.local_page_title(frame) == label or bool(self.text(frame, label, (115, 23, 550, 102)))
        if not found and label == "Apothecary":
            found = self.reader.apothecary_title_line(frame) is True
        if found:
            self.bot.observe_scene(frame, label)
        return found

    def frame(self):
        return self.bot.last_im if self.bot.frame_current else self.bot.shot()

    def open(self, label):
        frame = self.frame()
        from_map = (self.home is not None and self.opened is None and isinstance(frame, np.ndarray)
                    and self.bot.is_current_frame(frame) and self.reader.world_map_menu_visible(frame) is True)
        if not from_map:
            if self.title(frame, label):
                self.opened = label
                return frame
            if self.opened == label:
                return self.bot.wait_for(lambda im: self.title(im, label), limit=3)
            if self.title(frame, "Conscript"):
                self.opened = "Conscript"
                if label == "Barracks":
                    self.bot.tap(self.back)
                    frame = self.bot.wait_for(lambda im: self.title(im, label), limit=4)
                    if frame is not None:
                        self.opened = label
                    return frame
        box = {"Apothecary": (750, 155, 1160, 250), "Barracks": (105, 750, 360, 819),
               "Army": (1090, 400, 1250, 505)}[label]
        building = None

        def find_building(im):
            nonlocal building
            building = self.text(im, label, box)
            return building

        # A current world-map menu bypasses local heading OCR. The existing
        # native route must still verify the owned settlement and its Enter.
        if from_map or not self.settlement(frame):
            frame = self.enter_settlement(frame, find_building)
            if frame is None:
                return None
        else:
            find_building(frame)
        self.opened = "settlement"
        if building is None:
            return None
        x, y = building
        self.bot.tap(self.point(x, y - 75), verified_frame=frame)
        frame = self.bot.wait_for(lambda im: self.title(im, label), limit=5)
        if frame is not None:
            self.opened = label
        return frame

    def settlement(self, frame):
        return self.text(frame, "Main Hall", (600, 168, 900, 263))

    def enter_settlement(self, frame, ready):
        home = {"owner": self.home[0], "expected_home": self.home[1]} if self.home else {}
        if not self.bot.go_anchor("home", frame=frame, **home):
            return None
        frame = self.bot.last_im
        enter = self.text(frame, "Enter", (850, 340, 1300, 420))
        if not enter:
            return None
        self.bot.tap(self.point(*enter), verified_frame=frame)
        return self.bot.wait_for(ready, limit=5)

    def inspect_in_town_army(self, commander, *, outfit=False):
        """Verify the named in-town Army and its Outfit control before opening any draft."""
        def selected(frame):
            header = self.reader.outfit_commander(frame, expected=commander)
            return header is not None and normalized(header) == normalized(commander)

        frame = self.frame()
        visible = self.reader.outfit_reserve_status(frame, expected=commander)
        if visible is not None:
            self.opened = "Outfit"
            return visible
        if self.reader.outfit_reserve_status(frame) is not None:
            return None
        prompt = self.reader.army_auto_confirmation(frame)
        if isinstance(prompt, dict):
            return prompt
        frame = self.open("Army")
        if frame is None:
            return None
        if not selected(frame):
            frame = self.select_outfit_army(frame, commander)
            if frame is None:
                return None
            frame = self.bot.wait_for(lambda im: self.title(im, "Army") and selected(im), limit=3)
            if frame is None:
                return None
        if not outfit:
            if self.text(frame, "Outfit", (1300, 728, 1534, 840)):
                return {"panel": "army_in_town", "commander": self.reader.outfit_commander(frame)}
            return None
        prior = self.refill_state(frame, commander)
        opened = self.open_selected_outfit(frame, commander)
        if opened is None:
            return None
        if isinstance(prior, dict):
            return {**opened[1], "selected_army_before": prior}
        return opened[1]

    def open_selected_outfit(self, frame, commander):
        """Enter Outfit from a verified Army and return the frame with its matched stock."""
        button = self.text(frame, "Outfit", (1300, 728, 1534, 840))
        if not button:
            return None
        self.bot.tap(self.point(button[0], button[1] - 65), verified_frame=frame)
        stock = None

        def paired(value):
            return bool(value and normalized(value["commander"]) == normalized(commander))

        def explain(value):
            if not value:
                return False, "Outfit commander or reserve rows unreadable"
            return paired(value), f'Expected {commander}, Outfit identifies {value["commander"]}'

        def selected_stock(im):
            nonlocal stock
            def read_stock():
                return self.reader.outfit_reserve_status(im, expected=commander)

            if isinstance(im, np.ndarray) and self.bot.decision_evidence is not None:
                stock = self.bot.read_decision_gate(im, "refill_outfit_stock", read_stock, explain)
            else:
                stock = read_stock()
            return paired(stock)

        confirmed = self.bot.wait_for(selected_stock, limit=4)
        if confirmed is None:
            return None
        self.opened = "Outfit"
        self.bot.mark_workflow_progress(("selected Outfit stock", normalized(commander)))
        return confirmed, stock

    def inspect_outfit(self, commander):
        """Open the named Outfit view for evidence without touching its draft controls."""
        return self.inspect_in_town_army(commander, outfit=True)

    def refill_state(self, frame, commander):
        if frame is None:
            return None
        cached = self.refill_read
        if cached is None or cached[0] is not frame or cached[1] != commander:
            cached = self.refill_read = (frame, commander, self.reader.army_refill_state(frame, commander))
        return cached[2]

    def select_refill_army(self, commander):
        frame = self.open("Army")
        if frame is None:
            return None

        def selected(im):
            return self.title(im, "Army") and self.refill_state(im, commander) is not None

        if self.refill_state(frame, commander) is None:
            if self.select_outfit_army(frame, commander) is None:
                return None
            frame = self.bot.wait_for(selected, limit=2)
        if frame is not None:
            self.bot.mark_workflow_progress(("selected town army", normalized(commander)))
        return frame

    def observe_native_refill(self, commander):
        plan = self.bot.plan
        if not commander or plan.get("refill", {}).get("enabled") is False:
            return self.defer("troop refill is disabled")
        if any(normalized(row["commander"]) == normalized(commander) for row in plan.get("outfit", ())):
            return self.observation(reason="configured composition requires exact Outfit", retry_seconds=300)
        auto = native_refill_enabled(plan, commander)
        frame = self.select_refill_army(commander)
        before = self.refill_state(frame, commander)
        if before is None:
            return self.defer("in-town army and troop count could not be verified")
        commander = before["commander"]
        if auto and before["command_used"] == before["capacity"]:
            return self.observation(reason="army already at full command", retry_seconds=300,
                                    observed_at=self.bot.last_frame_at, native=True, **before)
        button = self.reader.army_refill_control(frame) if auto else None
        if button is None and before["troop_count"]:
            return self.defer("named in-town army verified but Auto unavailable; needs exact Outfit")
        evidence = {}
        limits = native_refill_limits(plan, commander)
        if not before["troop_count"] or limits is not None:
            opened = self.open_selected_outfit(frame, commander)
            if opened is None:
                return self.observation(reason="named Outfit reserves unavailable", retry_seconds=120)
            outfit_frame, outfit = opened
            names = outfit["positioned_labels"]
            stock = {troop: amount for troop in names if type(amount := outfit["visible_reserves"].get(troop)) is int}
            costs = {troop: cost for troop in stock if (cost := outfit["command_cost_hundredths"].get(troop)) is not None}
            native_offer = False
            if (not before["troop_count"] and button is not None and limits is None and not names
                    and before["formations"] and isinstance(outfit_frame, np.ndarray)):
                rows = self.reader.outfit_quantity_rows(outfit_frame)
                native_offer = bool(rows and len(rows) == before["formations"]
                                    and all(row["count"] == 0 for row in rows) and any(row["maximum"] for row in rows))
            if (not before["troop_count"] and (button is None or not (any(stock.values()) or native_offer) or not before["formations"])
                    and "reserve_points" in outfit):
                return self.prepare_empty_outfit(before, outfit_frame, outfit)
            frame = self.close_verified_outfit(outfit_frame)
            if not any(stock.values()) and not native_offer:
                return self.observation(reason="existing formation reserves unavailable; needs exact Outfit", retry_seconds=120)
            if self.refill_state(frame, commander) != before:
                return None
            evidence = {"positioned_stock": stock, "positioned_cost": costs,
                        "positioned_stock_complete": len(stock) == before["formations"]}
            button = self.reader.army_refill_control(frame)
            if button is None:
                return self.defer("Auto unavailable after the exact Outfit stock check")
        expected = {"native": True, "commander": before["commander"], "capacity": before["capacity"],
                    "command_before": before["command_used"], "troops_before": before["troop_count"]}
        if not before["troop_count"]:
            expected["formations_before"] = before["formations"]
        self.prepared = ("refill", expected, self.point(*button), frame)
        return self.observation(ready=True, native=True, native_control_verified=True, **before, **evidence)

    def prepare_empty_outfit(self, before, frame, outfit):
        """Build an unsaved formation in the verified native Outfit field."""
        commander = before["commander"]
        plan = self.bot.plan
        rules = formation_refill_policy(plan, commander)
        stock = troop_counts({name: n for name, n in outfit["visible_reserves"].items() if type(n) is int}, "Outfit reserves")
        costs = troop_counts(outfit["command_cost_hundredths"], "Outfit command costs")
        allowed = formation_reserve_choices(rules, stock, stock)
        totals = self.bot.maintenance.budget_totals(plan["session_id"])
        cap = plan.get("refill", {}).get("max_units_per_session")
        remaining = sum(stock.values()) - rules["global_reserve"]
        if cap is not None:
            if totals.get("refill_quantity_unverified"):
                return self.defer("earlier refill quantity is needed for the configured unit limit")
            remaining = min(remaining, cap - totals["refill_units"])
        required = required_troop_types(rules)
        if not allowed or remaining <= 0 or required - allowed.keys():
            return self.defer("empty Outfit has no verified reserve for its configured formation")
        requested = {name: n for name, n in rules.get("manual", {}).items() if n}
        if rules.get("ratios"):
            try:
                requested = allocate_troops(rules, outfit["command_capacity_hundredths"], {}, stock, costs,
                                            allowed, remaining, allow_partial=True)
            except ValueError:
                return self.defer("configured troop ratios could not be allocated from visible reserves")
        if any(allowed.get(name, 0) < n for name, n in requested.items()) or sum(requested.values()) > remaining:
            return self.defer("configured Outfit quantities exceed the verified reserves or unit budget")

        rows = self.reader.outfit_quantity_rows(frame)
        if rows is None or len(rows) != before["formations"] or any(row["count"] for row in rows):
            return self.defer("native Outfit zero-unit slots could not be verified")
        # Town can remove empty slots without returning troops. Fort drafts use
        # their own retained original-slot rule and cannot enter this path.
        while rows:
            amount = len(rows) - 1
            self.bot.tap(self.point(*rows[0]["remove"]), verified_frame=frame)
            frame, outfit, rows = self.wait_outfit_update(commander, lambda current, slots: len(slots) == amount
                                                        and all(row["count"] == 0 for row in slots))
            if frame is None:
                return self.defer("empty Outfit slot removal could not be verified")

        placed, selection = {}, {}
        optional = sorted(allowed.keys() - required, key=lambda name: (-allowed[name] * costs.get(name, 1), name))
        candidates = sorted(required, key=lambda name: (name not in requested, name))
        # The native field has three formation entries. Each is observed again
        # after placement; no remaining capacity is inferred from troop costs.
        slots = 3
        if len(candidates) > slots:
            return self.defer("configured troop types exceed the native formation slots")
        for name in (candidates + optional)[:slots]:
            if remaining <= 0 or outfit["command"]["used"] == before["capacity"]:
                break
            points = {troop_key(label): at for label, at in outfit["reserve_points"].items()}
            start = self.point(*points[name]) if name in points else None
            if start is None or not .08 <= start[0] <= .76:
                if name in required:
                    return self.defer("configured troop's reserve card not visible over the native Outfit field")
                continue
            expected = set(placed) | {name}
            pending_required = required - expected
            ceiling = min(allowed[name], remaining - sum(requested.get(other, 1) for other in pending_required))
            if ceiling <= 0:
                break
            self.bot.swipe(start, (start[0], .565), 360, verified_frame=frame)

            def new_slot(current, current_rows):
                names = {troop_key(label) for label in current["positioned_labels"]}
                return names == expected and len(current_rows) == len(expected) and self.outfit_new_slot(current_rows, placed) is not None

            frame, outfit, rows = self.wait_outfit_update(commander, new_slot)
            if frame is None:
                return self.defer("new named Outfit placement or its native quantity could not be verified")
            row = self.outfit_new_slot(rows, placed)
            goal = requested.get(name, max(1, min(ceiling, row["maximum"]) // (len(pending_required) + 1)))
            frame, outfit, rows = self.adjust_outfit_quantity(frame, outfit, rows, row, goal,
                                                              min(ceiling, goal), name in requested)
            if frame is None:
                return self.defer("native Outfit quantity could not be set and verified")
            row = self.outfit_new_slot(rows, placed)
            if row is None or not 0 < row["count"] <= ceiling or name in requested and row["count"] != goal:
                return self.defer("native Outfit draft does not match the configured quantity")
            placed[name] = row["remove"]
            selection[name] = row["count"]
            remaining -= row["count"]
            self.bot.mark_workflow_progress(("verified Outfit placement", normalized(commander), name, row["count"]))

        save = self.reader.outfit_save_control(frame)
        if (save is None or not selection or required - selection.keys() or len(rows) != len(selection)
                or any((row := self.outfit_row_near(rows, at)) is None or row["count"] != selection[name]
                       for name, at in placed.items())):
            return self.defer("named native Outfit draft or Save control could not be verified")
        fields = {"ready": True, "native_outfit": True, "outfit_enabled": True, "in_town": True,
                  "commander": commander, "capacity": before["capacity"], "formation_slots": slots,
                  "formation_complete": True, "army": {}, "stock": stock, "eligible": list(allowed),
                  "selection": selection, "formation_draft": selection, "command_cost": costs,
                  "command_capacity_units": outfit["command_capacity_hundredths"]}
        details = formation_refill_preview(plan, fields, totals)
        if details is None:
            return self.defer("native Outfit draft does not meet the configured troop or reserve policy")
        self.prepared = ("refill", details, save, frame)
        return self.observation(**fields)

    @staticmethod
    def outfit_row_near(rows, point):
        matching = [row for row in rows if abs(row["remove"][0] - point[0]) <= 26
                    and abs(row["remove"][1] - point[1]) <= 16]
        return matching[0] if len(matching) == 1 else None

    def outfit_new_slot(self, rows, placed):
        old = [self.outfit_row_near(rows, point) for point in placed.values()]
        new = [row for row in rows if row not in old]
        return new[0] if len(new) == 1 and all(row is not None for row in old) else None

    def wait_outfit_update(self, commander, ready):
        stock = rows = None

        def recognized(im):
            nonlocal stock, rows
            rows = self.reader.outfit_quantity_rows(im)
            if rows is None:
                return False
            stock = self.reader.outfit_reserve_status(im, expected=commander)
            return bool(stock and normalized(stock["commander"]) == normalized(commander) and ready(stock, rows))

        frame = self.bot.wait_for(recognized, limit=3)
        return (frame, stock, rows) if frame is not None else (None, None, None)

    def adjust_outfit_quantity(self, frame, outfit, rows, row, goal, ceiling, exact):
        if row["count"] == goal or not exact and 0 < row["count"] <= ceiling:
            return frame, outfit, rows
        point, name = row["remove"], outfit["commander"]
        left, right, _ = row["rail"]
        lower, upper = self.point(left, 0)[0], self.point(right, 0)[0]
        if not 0 < goal <= row["maximum"]:
            if exact or not row["maximum"]:
                return None, None, None
            goal = min(goal, row["maximum"])
        high, low = (upper, row["maximum"]), (lower, 0)
        positions = set()
        for _ in range(3):
            left, right, y = row["rail"]
            thumb = gold_slider_thumb(frame, self.point, left, right, y)
            if thumb is None or high[1] <= low[1]:
                break
            target = low[0] + (goal - low[1]) * (high[0] - low[0]) / (high[1] - low[1])
            pixel = round(target * frame.shape[1])
            if pixel in positions or pixel == round(thumb[0] * frame.shape[1]):
                break
            positions.add(pixel)
            previous = row["count"]
            names = outfit["positioned_labels"]
            self.bot.swipe(thumb, (target, thumb[1]), 260, verified_frame=frame)
            frame, outfit, rows = self.wait_outfit_update(name, lambda current, slots: current["positioned_labels"] == names
                and (updated := self.outfit_row_near(slots, point)) is not None and updated["count"] != previous)
            if frame is None:
                break
            row = self.outfit_row_near(rows, point)
            if row["count"] == goal or not exact and 0 < row["count"] <= ceiling:
                return frame, outfit, rows
            sample = gold_slider_thumb(frame, self.point, *row["rail"])
            if sample is None:
                break
            if row["count"] < goal:
                low = (sample[0], row["count"])
            else:
                high = (sample[0], row["count"])
        return None, None, None

    def select_outfit_army(self, frame, commander):
        """Find a fully visible named row on either side of the current roster position."""
        # The town roster can reopen below the selected army. Look toward the top first.
        wanted = normalized(commander)
        for up in (True, False):
            pages = set()
            while frame is not None:
                names = frozenset(row["name"] for row in self.bot.visible_army_rows(frame))
                if not names or names in pages:
                    break
                pages.add(names)
                identity = frozenset(normalized(name) for name in names)
                self.bot.mark_workflow_progress(("town roster", identity))
                if wanted in identity and self.bot.tap_army_row(frame, commander):
                    return frame
                changed = self.bot.scroll_armies(names, up=up, screen_check=lambda im: self.title(im, "Army"),
                                                return_settled_page=True)
                if changed is None:
                    frame = self.frame()
                    break
                frame = changed
                if not self.bot.is_current_frame(frame):
                    return None
        return None

    def survey_outfit(self, commander, stock_troop=None):
        """Collect separate formation, draft and authoritative stock evidence under one survey."""
        start = self.frame()
        notice = self.reader.army_refill_notice(start) if self.title(start, "Army") else None
        notice_at = self.bot.last_frame_at
        result = self.inspect_outfit(commander)
        if result is None or result["panel"] != "outfit_reserves":
            return result
        frame = self.frame()
        rules = formation_refill_policy(self.bot.plan, result["commander"])
        visible = result["visible_reserves"]
        exact = {label: count for label, count in visible.items() if type(count) is int}
        choices = formation_reserve_choices(rules, exact, exact)
        candidates = {label: choices[troop_key(label)] for label in visible if troop_key(label) in choices}
        required = required_troop_types(rules)
        observed = {troop_key(label) for label in exact}
        evidence = {**result, "observed_at": self.bot.last_frame_at, "draft_allocation": None,
                    "outfit_field_text": self.reader.outfit_field_evidence(frame),
                    "visible_reserve_candidates": candidates,
                    "required_reserves_unobserved": sorted(required - observed)}
        if notice and normalized(notice["commander"]) == normalized(commander):
            evidence["army_refill_notice"] = {**notice, "observed_at": notice_at}
        self.bot.annotate_decision_frame(frame, "outfit_reserve_survey", **evidence)
        self.bot.retain_decision_evidence("outfit-survey", "verified named Outfit reserve observation",
                                          current_only=True, commander=result["commander"])
        if stock_troop:
            if self.opened == "Outfit":
                evidence["barracks_stock"] = self.inspect_refill_stock(stock_troop)
            else:
                evidence["barracks_stock"] = None
                evidence["stock_observation_reason"] = "pre-existing Outfit view left open"
        return evidence

    def inspect_refill_stock(self, troop):
        """Read one exact named Barracks card, including a card currently training."""
        frame = self.leave_outfit(self.frame())
        if frame is None:
            return None
        self.bot.tap(self.back, verified_frame=frame)
        if self.bot.wait_for(self.settlement, limit=5) is None:
            return None
        self.opened = "settlement"
        frame = self.open("Barracks")
        if frame is None:
            return None
        _, card = self.find_training_card(frame, [troop])
        if card is None:
            return None
        return {"source": "Barracks", "troop": troop, "stock": card["stock"],
                "training": card["training"], "observed_at": self.bot.last_frame_at}

    def leave_outfit(self, frame):
        if self.reader.outfit_reserve_status(frame) is None:
            return None
        return self.close_verified_outfit(frame)

    def close_verified_outfit(self, frame):
        self.bot.tap(self.back, verified_frame=frame)
        frame = self.bot.wait_for(lambda im: self.title(im, "Army"), limit=4)
        if frame is not None:
            self.opened = "Army"
        return frame

    def inspect_levy(self):
        """Find the city entry or read the already-open panel without claiming gold."""
        frame = self.frame()
        if self.title(frame, "Gold Levy"):
            tokens = self.reader.read(frame, 180, 90, 1340, 770)
            return {"panel": "gold_levy", "observed_at": self.bot.last_frame_at,
                    "visible_text": [{"text": text, "position": [round(x), round(y)]} for text, x, y in tokens],
                    "needed": ["exact free and gem offers", "matching gold, claims and gem balances"]}

        if not self.levy_entry(frame) and not self.settlement(frame):
            frame = self.enter_settlement(frame, self.levy_entry)
        entry = self.levy_entry(frame) if frame is not None else None
        if not entry:
            return None
        return {"panel": "gold_levy_entry", "observed_at": self.bot.last_frame_at,
                "entry_position": [round(x) for x in entry],
                "needed": ["evidence that opening the entry does not claim gold", "exact offer and wallet readback"]}

    def levy_entry(self, frame):
        if self.settlement(frame):
            return self.text(frame, "Gold Levy", (300, 445, 510, 540))
        return None

    def levy_entry_state(self, frame):
        """Read the city's red availability badge and the top-bar wallet before an entry attempt."""
        entry = self.levy_entry(frame)
        if entry is None:
            return None
        x, y = map(round, entry)
        box = (x + 19, y - 129, x + 55, y - 86)
        height, width = frame.shape[:2]
        (left, top), (right, bottom) = self.point(*box[:2]), self.point(*box[2:])
        badge = frame[round(top * height):round(bottom * height), round(left * width):round(right * width)]
        if not badge.size:
            return None
        hue = cv2.cvtColor(badge, cv2.COLOR_BGR2HSV)
        red = cv2.inRange(hue, (0, 95, 115), (14, 255, 255)) | cv2.inRange(hue, (169, 95, 115), (179, 255, 255))
        if np.count_nonzero(red) < red.size * .15:
            return None
        count = self.reader.read_fixed_line(frame, box, minimum_score=.8, scale=3)
        if not isinstance(count, str) or re.fullmatch(r"[1-9]\d*", count) is None:
            return None
        tokens = self.reader.read(frame, 770, 1, 1182, 46)
        gems = [int(token.replace(",", "")) for token, tx, _ in tokens if 1055 <= tx <= 1128
                and re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", token)]
        gold = [token.rstrip("+") for token, tx, _ in tokens if 925 <= tx <= 994
                and re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?[KkMm])\+?", token)]
        if len(gems) != 1 or len(gold) != 1:
            return None
        return {"claims_remaining": int(count), "gems_owned": gems[0], "gold_display": gold[0],
                "entry": self.point(x, y - 75), "observed_at": self.bot.last_frame_at}

    def qualify_levy_entry(self):
        frame = self.frame()
        if not self.settlement(frame):
            frame = self.enter_settlement(frame, self.levy_entry)
        before = self.levy_entry_state(frame) if frame is not None else None
        if before is None:
            return None
        self.bot.annotate_decision_frame(frame, "gold_levy_entry_before", **before)
        if not self.bot.maintenance.open_levy_entry_once(
            self.bot.plan, self.bot.revision, before, self.bot.action_allowed,
            lambda: self.bot.tap(before["entry"], mutation=True, verified_frame=frame),
        ):
            return None

        def changed(image):
            if self.title(image, "Gold Levy"):
                return True
            current = self.levy_entry_state(image)
            return bool(current and current["claims_remaining"] < before["claims_remaining"])

        after = self.bot.wait_for(changed, limit=3)
        after = after if after is not None else self.frame()
        native_state = self.levy_entry_state(after)
        tokens = self.reader.read(after, 144, 45, 1375, 790)
        observation = {"before": before, "city_after": native_state,
                       "levy_heading": self.title(after, "Gold Levy"),
                       "visible_text": [{"text": text, "position": [round(x), round(y)]} for text, x, y in tokens]}
        self.bot.annotate_decision_frame(after, "gold_levy_entry_after", **observation)
        self.bot.retain_decision_evidence("levy-entry", "one authorized Gold Levy entry with before and after frames")
        return observation

    def levy_panel(self, frame, *, title_verified=False):
        """Read the attempt count, per-levy quote, and exact payment controls from one frame."""
        if not title_verified and not self.title(frame, "Gold Levy"):
            return None
        rows = self.reader.read(frame, 500, 492, 900, 670)
        buttons = self.reader.read(frame, 420, 650, 1020, 770)
        wallet = self.reader.read(frame, 1040, 22, 1361, 75)

        def match(text, *, rows=rows):
            matches = [parsed for value, _, _ in rows if (parsed := re.fullmatch(text, value.strip(), re.I))]
            return matches[0] if len(matches) == 1 else None

        count = match(r"Levy attempts[.:]?\s*(\d+)\s*/\s*(\d+)")
        award = match(r"Per levy[.:]?\s*(\d[\d,]*)")
        timer = match(r"Next levy[.:]?\s*(\d{1,3}):(\d{2}):(\d{2})")
        if count is None or timer is None:
            return None
        attempts, capacity = map(int, count.groups())
        hours, minutes, seconds = map(int, timer.groups())
        if not 0 <= attempts <= capacity or minutes >= 60 or seconds >= 60:
            return None

        number = r"(?:\d+|\d{1,3}(?:,\d{3})+)"
        gold = match(number + r"|\d+(?:\.\d+)?[km]", rows=[row for row in wallet if row[1] < 1200])
        gems = match(number, rows=[row for row in wallet if row[1] >= 1200])
        if gold is None or gems is None:
            return None
        gold_display = gold[0]
        exact_gold = int(gold_display.replace(",", "")) if re.fullmatch(number, gold_display) else None
        gem_count = int(gems[0].replace(",", ""))
        base_gold = int(award[1].replace(",", "")) if award else None
        price = match(number, rows=[row for row in buttons if row[1] < 620 and row[2] < 720])
        controls = {}
        for mode, label in (("free", "Levy"), ("double", "Double Levy")):
            hits = [(x, y) for token, x, y in buttons if token == label and y >= 720]
            if len(hits) == 1:
                controls[mode] = self.point(*hits[0])
        return {
            "native_offer": True, "verified_ui": True, "claims_remaining": attempts,
            "claims_capacity": capacity, "gold_display": gold_display, "gold_owned": exact_gold,
            "gems_owned": gem_count, "reset_in_seconds": hours * 3600 + minutes * 60 + seconds,
            "free_gold": base_gold, "free_cost_gems": 0 if "free" in controls else None,
            "double_gold": 2 * base_gold if base_gold and "double" in controls else None,
            "double_cost_gems": int(price[0].replace(",", "")) if price else None, "controls": controls,
        }

    def open_levy_panel(self):
        frame = self.frame()
        if self.title(frame, "Gold Levy"):
            self.opened = "Gold Levy"
            return frame
        if not self.settlement(frame):
            frame = self.enter_settlement(frame, self.levy_entry)
        entry = self.levy_entry(frame) if frame is not None else None
        if entry is None:
            return None
        self.opened = "settlement"
        self.bot.tap(self.point(entry[0], entry[1] - 75), verified_frame=frame)
        frame = self.bot.wait_for(lambda image: self.title(image, "Gold Levy"), limit=4)
        if frame is not None:
            self.opened = "Gold Levy"
        return frame

    def observe_levy(self):
        frame = self.open_levy_panel()
        panel = self.levy_panel(frame, title_verified=True) if frame is not None else None
        if panel is None:
            return self.observation(reason="Gold Levy quote unreadable", retry_seconds=120)
        if not panel["claims_remaining"]:
            return self.observation(next_available_at=self.bot.last_frame_at + panel["reset_in_seconds"],
                                    reason="waiting for the native Gold Levy timer")
        self.bot.mark_workflow_progress(("gold levy", "available", panel["claims_remaining"]))
        observed = self.observation(**panel, ready=True, job={"id": LEVY_QUEUE, "state": "free"},
                                    offer_id=f"levy:{self.bot.last_frame_at:.6f}")
        session = self.bot.plan.get("session_id")
        details = proposal("levy", self.bot.plan, observed, self.bot.maintenance.budget_totals(session))
        if details is not None and details["mode"] in panel["controls"]:
            self.prepared = ("levy", details, panel["controls"][details["mode"]], frame)
        return observed if self.prepared else {**observed, "ready": False,
                                              "reason": "configured Gold Levy offer unavailable"}

    def levy_receipt(self, intent):
        frame = self.frame()
        if not self.title(frame, "Gold Levy"):
            frame = self.open_levy_panel()
        if frame is None:
            return None

        def accepted(image):
            panel = self.levy_panel(image)
            if (not panel or panel["claims_remaining"] != intent["claims_before"] - 1
                    or panel["gems_owned"] != intent["gems_before"] - intent["gem_cost"]):
                return None
            return panel

        panel = accepted(frame)
        if panel is None:
            frame = self.bot.wait_for(accepted, limit=3)
            panel = accepted(frame) if frame is not None else None
        if panel is None:
            return None
        self.bot.annotate_decision_frame(frame, "levy_receipt", **panel)
        return self.observation(
            **panel, levy_receipt={"id": intent["offer_id"], "offer_id": intent["offer_id"],
                                   "gold": intent["gold"], "gem_cost": intent["gem_cost"],
                                   "mode": intent["mode"], "native_success": True},
            next_available_at=(self.bot.last_frame_at + panel["reset_in_seconds"]
                               if not panel["claims_remaining"] else None),
            retry_seconds=1, reason="next Gold Levy check",
        )

    def inspect_recall(self, commander, expected, portrait):
        """Focus one known return using its portrait and confirm its exact reverse route."""
        frame = self.frame()
        wanted = normalized(commander)
        if self.bot.search_scene(frame) != "map":
            return None

        def shortcut(image):
            return self.reader.matching_return_shortcut(image, portrait) if portrait is not None else None

        def confirmed(image):
            route = self.reader.focused_march_route(image)
            if (route and normalized(route["commander"]) == wanted
                    and route["source"] == expected["origin"] and route["destination"] == expected["destination"]):
                seconds = self.reader.focused_march_countdown(image, route["commander"])
                timer_source = "named map countdown"
                if seconds is None and (row := shortcut(image)) is not None:
                    times = [remaining for y, remaining in self.reader.march_shortcut_countdowns(image) if y == row]
                    seconds = times[0] if len(times) == 1 else None
                    timer_source = "matching shortcut countdown"
                if type(seconds) is int and seconds > 0:
                    return {**route, "remaining_seconds": seconds, "timer_source": timer_source}
            return None

        route = confirmed(frame)
        if route is None:
            row = shortcut(frame)
            if row is None:
                return None
            self.bot.tap(self.point(58, row), verified_frame=frame)
            frame = self.bot.wait_for(confirmed, limit=3)
            route = confirmed(frame) if frame is not None else None
        if route is None or not self.bot.is_current_frame(frame):
            return None
        return {"panel": "returning_army", "observed_at": self.bot.last_frame_at, **route,
                "needed": ["exact native offer and wallet or item inventory",
                           "matching countdown reduction or arrival and payment receipt"]}

    @staticmethod
    def return_speedup_entry(frame):
        """Match the two chevron tips in the focused card's right-hand control."""
        if not isinstance(frame, np.ndarray):
            return None
        h, w = frame.shape[:2]
        patch = frame[round(82 * h / 360):round(101 * h / 360),
                      round(607 * w / 640):round(631 * w / 640)]
        if patch.size == 0:
            return None
        patch = cv2.resize(patch, (24, 19), interpolation=cv2.INTER_AREA)
        bright = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) >= 138
        _, _, stats, _ = cv2.connectedComponentsWithStats(bright.astype(np.uint8))
        marks = [(x, y, width, height) for x, y, width, height, area in stats[1:]
                 if 2 <= x <= 7 and 1 <= y <= 5 and 14 <= width <= 21 and 10 <= height <= 17
                 and 65 <= area <= 170]
        if len(marks) != 1:
            return None
        top_tip = bright[3:6, :].any(axis=0).nonzero()[0]
        middle_tip = bright[7:12, :].any(axis=0).nonzero()[0]
        bottom_tip = bright[12:16, :].any(axis=0).nonzero()[0]
        if (top_tip.size and middle_tip.size and bottom_tip.size
                and middle_tip[-1] >= max(top_tip[-1], bottom_tip[-1]) + 2):
            return (620 / 640, 91 / 360)
        return None

    def open_recall_offer(self, route):
        frame = self.frame()
        entry = self.return_speedup_entry(frame)
        if entry is None or not self.bot.is_current_frame(frame):
            return False
        self.bot.annotate_decision_frame(frame, "return_quote_source", **route)
        self.bot.tap(entry, verified_frame=frame)
        self.opened = "return speedup offer"
        return True

    def inspect_recall_offer(self, commander, expected, portrait):
        """Open the verified return-speedup sheet and read the native Finish NOW option."""
        route = self.inspect_recall(commander, expected, portrait)
        if route is None or not self.open_recall_offer(route):
            return route
        offer = None

        def ready(frame):
            nonlocal offer
            offer = self.reader.recall_finish_option(frame)
            return offer is not None

        frame = self.bot.wait_for(ready, limit=4)
        if offer is None or not self.bot.is_current_frame(frame):
            return {**route, "offer_status": "return speedup screen could not be verified"}
        self.bot.annotate_decision_frame(frame, "return_offer", **offer)
        return {**route, **offer, "panel": "return_speedup_offer"}

    def restore_after_recall_survey(self):
        """Close the recognized native offer through shared map recovery."""
        frame = self.frame()
        if self.reader.overworld_modal(frame) == "recall speedup":
            close = self.reader.overworld_modal_close(frame)
            if close is None:
                return False
            self.bot.tap(close, verified_frame=frame)
            restored = self.bot.wait_for_search_surface()
        elif self.bot.maintenance.pending is not None:
            restored = frame
        else:
            restored = self.bot.recover_native_map(frame)
        return restored is not None and bool(self.accept_already_on_map(restored))

    def observe_owned_recall(self, subject):
        orders = self.bot.current_return_orders()
        order = orders.get(subject)
        if order is None:
            return self.defer("no current matching return order")
        if self.bot.search_scene(self.frame()) != "map" and self.bot.to_map() is None:
            return self.defer("map unavailable for current return")
        expected = {"origin": order["coordinates"], "destination": order["home"]}
        route = self.inspect_recall(order["commander"], expected, order.get("shortcut_portrait"))
        if route is None:
            return self.defer("could not verify this returning commander and route")
        if not self.open_recall_offer(route):
            return self.defer("native return speedup control is unavailable")
        offer = None

        def read_owned(frame):
            nonlocal offer
            offer = self.reader.recall_owned_offer(frame)
            return offer is not None

        frame = self.bot.wait_for(read_owned, limit=4)
        if offer is None or not self.bot.is_current_frame(frame):
            return self.defer_recall_offer(order["commander"], "exact native recall item offer is unreadable")
        if offer["point"] is None or offer["remaining_seconds"] <= 0:
            return self.defer_recall_offer(order["commander"], "native Recall Speed+ Use is unavailable")
        job = {"id": f"return:{subject}", "job_id": return_job_identity(order),
               "state": "returning", "remaining_seconds": offer["remaining_seconds"], **expected}
        observed = self.observation(ready=True, commander=order["commander"], job=job, item=offer["item"],
                                    owned_speedups=offer["count"], item_seconds=offer["seconds"],
                                    eligible_items={offer["item"]: {"count": offer["count"], "seconds": offer["seconds"]}},
                                    gem_cost=0, uses_owned_item=True, verified_ui=True)
        roster = self.bot.maintenance_roster()
        roster["return_routes"] = self.bot.current_return_routes()
        details = proposal("recall_speedup", self.bot.plan, observed,
                           self.bot.maintenance.budget_totals(self.bot.plan["session_id"]), subject=subject, roster=roster)
        if details is None:
            self.bot.annotate_decision_frame(frame, "return_offer", **offer)
            return self.defer_recall_offer(order["commander"], "no verified eligible recall item")
        self.prepared = "recall_speedup", details, offer["point"], frame
        return observed

    def defer_recall_offer(self, commander, reason):
        frame = self.bot.last_im
        config = self.bot.plan.get("recall_speedups", {})
        if recall_rules(config, commander)["gems_enabled"] and self.bot.is_current_frame(frame):
            if offer := self.reader.recall_finish_option(frame):
                reason = f"{reason}; Finish NOW shows no verified gem quote"
                self.bot.annotate_decision_frame(frame, "recall_finish_unpriced", **offer)
        self.bot.retain_decision_evidence("recall-survey", reason)
        return self.defer(reason)

    def owned_recall_receipt(self, intent):
        self.recall_receipt_is_transient = False
        # The journal can add a receipt backoff while the original offer remains open.
        action = {key: value for key, value in intent.items() if key not in ("receipt_misses", "receipt_retry_at")}
        if self.recall_intent != action or intent.get("payment") is not None:
            return None

        accepted = None

        def adjusted(frame):
            nonlocal accepted
            offer = self.reader.recall_owned_offer(frame)
            if (offer is not None and offer["item"] == intent["item"] and offer["seconds"] == intent["item_seconds"]
                    and offer["count"] == intent["owned_before"] - 1):
                accepted = offer
            elif offer is None and self.reader.recall_item_used(frame, intent["item"]) is True:
                accepted = {"item": intent["item"], "seconds": intent["item_seconds"], "count": None,
                            "remaining_seconds": None, "native_notice": True}
            return accepted is not None

        frame = self.frame()
        if not adjusted(frame):
            frame = self.bot.wait_for(adjusted, limit=3)
        if accepted is None or not self.bot.is_current_frame(frame):
            last = self.bot.last_im
            self.recall_receipt_is_transient = (self.bot.is_current_frame(last) and self.bot.search_scene(last) == "map"
                                                and self.reader.world_map_menu_visible(last) is True
                                                and self.reader.overworld_modal(last) is None)
            self.bot.retain_decision_evidence("recall-survey", "owned recall item has no exact post-use receipt")
            return None
        remaining = accepted["remaining_seconds"]
        job = {"id": intent["queue_id"], "job_id": intent["job_id"], "origin": intent["origin"],
               "destination": intent["destination"], "state": "arrived" if remaining == 0 else "returning",
               "remaining_seconds": remaining}
        applied = {"id": f"{job['job_id']}:{intent['at']:.6f}", "job_id": job["job_id"],
                   "item": accepted["item"], "seconds": accepted["seconds"]}
        notice = accepted["item"] if accepted.get("native_notice") else None
        self.bot.annotate_decision_frame(frame, "return_receipt", job=job, applied=applied, owned=accepted["count"], notice=notice)
        reason = "native item-use notice" if notice else "native recall timer and item inventory observed after Use"
        self.bot.retain_decision_evidence("recall-survey", reason)
        return self.observation(job=job, applied=applied, commander=intent["commander"],
                                owned_speedups=accepted["count"], native_item_notice=notice)

    def open_conscript(self, frame):
        button = self.text(frame, "Conscript", (1250, 766, 1425, 815))
        if button is None:
            return None
        self.bot.tap(self.point(button[0], button[1] - 82))
        view = self.bot.wait_for(lambda im: self.title(im, "Conscript"), limit=5)
        if view is not None:
            self.opened = "Conscript"
        return view

    def conscript_exit_button(self, frame):
        return conscript_discard(self.reader.read(frame, 415, 185, 1045, 610))

    def leave_conscript(self, frame, exit_button):
        if exit_button is None:
            if not self.title(frame, "Conscript"):
                return None
            self.bot.tap(self.back, verified_frame=frame)
            frame = self.bot.wait_for(lambda im: self.title(im, "Barracks") or self.conscript_exit_button(im), limit=5)
            if frame is None:
                return None
            if self.title(frame, "Barracks"):
                return frame
            exit_button = self.conscript_exit_button(frame)
        if exit_button is None or self.bot.maintenance.pending is not None:
            return None
        self.bot.tap(self.point(*exit_button), verified_frame=frame)
        return self.bot.wait_for(lambda im: self.title(im, "Barracks"), limit=5)

    def resume_from_conscript_exit(self, frame):
        if not self.title(frame, "Conscript") and self.conscript_exit_button(frame) is None:
            return True
        if self.bot.maintenance.pending is not None:
            return False
        self.opened = "Conscript"
        return self.return_to_sweep(self.bot.action_allowed)

    def return_to_sweep(self, check_control):
        check_control()
        if self.opened == "return speedup offer":
            return self.restore_after_recall_survey()
        if getattr(type(self.bot), "recover_native_map", None) is not None:
            return self.recover_to_sweep()
        frame = self.frame()
        if self.opened is None:
            return self.accept_already_on_map(frame)
        if self.opened == "Treatment Speed+":
            frame = self.close_speedup(frame)
            if frame is None:
                return False
        if self.opened == "Conscript":
            exit_button = self.conscript_exit_button(frame)
            if exit_button is None and not self.title(frame, "Conscript"):
                return self.accept_already_on_map(frame)
            frame = self.leave_conscript(frame, exit_button)
            if frame is None:
                return False
            self.opened = "Barracks"
        if self.opened == "Outfit":
            frame = self.leave_outfit(frame)
            if frame is None:
                return False
        if self.opened in ("Apothecary", "Barracks", "Army", "Gold Levy"):
            if self.opened == "Army" and (controls := self.reader.army_auto_confirmation(frame, controls=True)):
                self.bot.tap(self.point(*controls["Cancel"]), verified_frame=frame)
                frame = self.bot.wait_for(lambda im: self.title(im, "Army"), limit=3)
                if frame is None:
                    return False
            if not self.title(frame, self.opened):
                return self.accept_already_on_map(frame)
            self.bot.tap(self.back, verified_frame=frame)
            frame = self.bot.wait_for(self.settlement, limit=5)
            if frame is None:
                return False
            self.opened = "settlement"
        if self.opened == "settlement":
            if not self.settlement(frame):
                return self.accept_already_on_map(frame)
            self.bot.tap(self.back, verified_frame=frame)
            if self.bot.wait_for_search_surface() is None:
                return False
        self.opened = None
        return True

    def recover_to_sweep(self):
        frame = self.bot.last_im if self.bot.has_fresh_frame() else None
        recover = getattr(type(self.bot), "recover_native_map", None)
        if recover is not None:
            result = recover(self.bot, frame, preserve_search=True)
            if result is not None:
                self.opened = None
            return result is not None
        frame = self.bot.shot() if frame is None else frame
        if self.conscript_exit_button(frame) is not None:
            self.opened = "Conscript"
        elif self.reader.treatment_speed_inventory(frame) is not None:
            self.opened = "Treatment Speed+"
        else:
            titles = [text.strip() for text, _, _ in self.reader.read(frame, 115, 23, 550, 102)
                      if text.strip() in ("Apothecary", "Barracks", "Conscript")]
            if len(titles) > 1:
                return False
            self.opened = titles[0] if titles else None
            if self.opened is None and self.settlement(frame):
                self.opened = "settlement"
        return self.return_to_sweep(self.bot.action_allowed)

    def accept_already_on_map(self, frame):
        if self.bot.search_scene(frame) not in ("map", "search") or self.reader.army_order_footer_visible(frame):
            return False
        self.opened = None
        return True

    def observe(self, kind, subject):
        self.prepared = None
        if kind == "refill":
            return self.observe_native_refill(subject)
        if kind == "heal":
            return self.observe_heal()
        if kind == "training":
            return self.observe_training(subject) or self.observation(
                reason="training screen or exact draft could not be verified", retry_seconds=120)
        if kind == "owned_speedup":
            return self.observe_speedup()
        if kind == "recall_speedup":
            return self.observe_owned_recall(subject)
        if kind == "levy":
            return self.observe_levy()
        return None

    def survey_heal(self):
        """Observe the Select All preview without preparing or submitting a treatment."""
        self.prepared = None
        frame = self.open("Apothecary")
        if frame is None:
            return None
        capacity = self.reader.apothecary_capacity(frame)
        footer = self.reader.treatment_footer(frame)
        evidence = {"panel": APOTHECARY, "occupancy": capacity, "active_treatment": footer["active"]}
        select = footer["buttons"].get("Select all")
        if not capacity or not capacity["used"] or footer["active"] or select is None:
            return evidence
        self.bot.tap(self.point(*select), verified_frame=frame)
        frame, quote_seen = self.wait_for_selected_treatment()
        if frame is None:
            return {**evidence, "reason": "selected rows unreadable" if quote_seen else "Select All quote unreadable"}
        initial_quote = self.reader.treatment_footer(frame)["draft"]
        initial_capacity = self.reader.treatment_selector_capacity(frame)
        displayed_units = Decimal(str(capacity["used"])) * COMMAND_UNITS_PER_POINT
        rows = {}
        named_units = None

        def complete(roster):
            nonlocal rows, named_units
            rows = roster
            named_units = treatment_command_units({name: total for name, (_, total) in rows.items()})
            return named_units == displayed_units

        result = self.scan_treatment(frame, draft=True, complete=complete)
        last = self.frame()
        verified_panel = self.title(last, "Apothecary")
        return {**evidence, "initial_quote": initial_quote, "initial_selection_capacity": initial_capacity,
                "last_quote": self.reader.treatment_footer(last)["draft"] if verified_panel else None,
                "last_selection_capacity": self.reader.treatment_selector_capacity(last) if verified_panel else None,
                "last_occupancy": self.reader.apothecary_capacity(last) if verified_panel else None,
                "named_roster": {name: {"selected": chosen, "wounded": total}
                                 for name, (chosen, total) in rows.items()},
                "named_command_units": named_units, "displayed_command_units": f"{displayed_units.normalize():f}",
                "roster_matches_occupancy": result is not None}

    def wait_for_selected_treatment(self):
        quote_seen = False

        def selected_roster_ready(image):
            nonlocal quote_seen
            quote = self.reader.treatment_footer(image)["draft"]
            if not quote or quote["grain_cost"] <= 0:
                return False
            quote_seen = True
            return self.read_treatment_rows(image, draft=True) is not None

        frame = self.bot.wait_for(selected_roster_ready, limit=4)
        return frame, quote_seen

    def observe_heal(self):
        frame = self.open("Apothecary")
        if frame is None:
            return self.defer("Apothecary screen unavailable")
        footer = self.reader.treatment_footer(frame)
        active = footer["active"]
        if active:
            if active["remaining_seconds"] == 0:
                return self.defer("treatment still marked active at zero", 45)
            return self.observation(job=self.busy_job(APOTHECARY, active["remaining_seconds"]))
        settings = self.bot.plan["apothecary"]
        restricted = bool(settings.get("include") or settings.get("exclude"))
        if ("Select all" not in footer["buttons"]
                and self.text(frame, "No wounded soldiers in need of treatment", (700, 381, 1315, 474))):
            return self.defer("no wounded troops displayed", 180)
        if not restricted and settings["threshold_percent"] == 0:
            return self.observe_native_heal(frame, footer, {}, settings)
        capacity = self.reader.apothecary_capacity(frame)
        occupancy_frame = frame
        if capacity and capacity["used"] == 0:
            return self.defer("no wounded troops displayed", 180)
        if not capacity:
            return self.defer("Apothecary occupancy unreadable")
        if not apothecary_due(settings, capacity["used"], capacity["capacity"]):
            return self.defer("wounds below treatment threshold", 180)
        if not restricted:
            return self.observe_native_heal(frame, footer, capacity, settings)
        displayed_weight = Decimal(str(capacity["used"])) * COMMAND_UNITS_PER_POINT

        def complete(rows):
            observed_weight = treatment_command_units({name: total for name, (_, total) in rows.items()})
            self.bot.annotate_decision_frame(self.bot.last_im, "treatment_total", rows=rows,
                                             displayed_command_units=str(displayed_weight),
                                             roster_command_units=observed_weight)
            return observed_weight == displayed_weight

        desired = lambda troop, total: total if eligible_treatment(settings, troop) else 0
        result = self.scan_treatment(frame, draft=True, complete=complete, desired=desired,
                                     complete_at_end=lambda _, rows: bool(rows))
        if result is None:
            return self.defer("full wounded roster or selected quantities unreadable", 180)
        frame, rows = result
        selected = {name: chosen for name, (chosen, _) in rows.items() if chosen}
        expected = {name: total for name, (_, total) in rows.items() if total and desired(name, total)}
        if selected != expected:
            return self.defer("treatment draft differs from the requested troop selection", 180)
        if not selected:
            return self.defer("configured troop selection has no wounded troops", 180)
        quote = self.native_treatment_quote(frame)
        if not quote:
            return self.defer("exact treatment price, duration or Treat button unreadable")
        draft, price, action = quote
        if frame is not occupancy_frame and self.reader.apothecary_capacity(frame) != capacity:
            return self.defer("Apothecary occupancy changed or became unreadable while checking the roster")
        unaffordable = {}
        spent = self.bot.maintenance.totals(self.bot.plan["session_id"])["heal_spend"]
        budget = treatment_grain_budget(settings, price[1], spent)
        if not budget:
            return self.defer("no grain available for treatment within the reserve and session limits", 180)
        if budget < price[0]:
            full_grain = price[0]
            fitted = self.fit_affordable_treatment(frame, quote, budget, selection=selected)
            if fitted is None:
                return self.defer("no verified affordable treatment draft within the requested troop selection", 180)
            frame, (draft, price, action) = fitted
            unaffordable["unaffordable_full_grain"] = full_grain
        if action is None:
            return self.defer("verified Treat action unavailable")
        units = sum(selected.values())
        spend = {"grain": price[0]}
        proof = {"selection": selected, "units": units, "spend": spend,
                 "duration_seconds": draft["duration_seconds"], "queue_id": APOTHECARY, **unaffordable}
        self.prepared = "heal", proof, self.point(*action), frame
        return self.observation(ready=True, job={"id": APOTHECARY, "state": "free"}, **capacity,
                                selection=selected, wounded={name: total for name, (_, total) in rows.items()},
                                heal_cost=spend,
                                duration_seconds=draft["duration_seconds"], resources={"grain": price[1]},
                                verified_ui=True, **unaffordable)

    def native_treatment_quote(self, frame):
        footer = self.reader.treatment_footer(frame)
        draft, price = footer["draft"], footer["quote"]
        if draft and price and not footer["active"] and 0 < price[0] == draft["grain_cost"]:
            candidate = footer["buttons"].get("Treat")
            action = candidate if candidate and self.reader.treatment_action_enabled(frame, candidate) else None
            return draft, price, action
        return None

    def observe_native_heal(self, frame, footer, capacity, settings):
        select = footer["buttons"].get("Select all")
        if select is None:
            return self.defer("native Select all control unreadable")
        spent = self.bot.maintenance.totals(self.bot.plan["session_id"])["heal_spend"]
        quote = budget = None

        def selection_ready(image):
            nonlocal quote, budget
            quote = self.native_treatment_quote(image)
            if quote is None:
                return False
            budget = treatment_grain_budget(settings, quote[1][1], spent)
            return quote[2] is not None or budget is not None and quote[1][0] > budget

        self.bot.tap(self.point(*select), verified_frame=frame)
        frame = self.bot.wait_for(selection_ready, limit=3)
        if frame is None:
            if quote is not None:
                return self.defer("verified Treat action unavailable")
            return self.defer("native Select all quote unreadable")
        draft, price, action = quote
        if not budget:
            return self.defer("no grain available for treatment within the reserve and session limits", 180)
        mode, extra = "all", {}
        if price[0] > budget:
            extra["unaffordable_full_grain"] = price[0]
            adjusted = self.fit_affordable_treatment(frame, quote, budget)
            if adjusted is None:
                return self.defer("no verified affordable native treatment draft available", 180)
            frame, (draft, price, action) = adjusted
            mode = "affordable"
        if action is None:
            return self.defer("verified Treat action unavailable")
        spend = {"grain": price[0]}
        proof = {"native_treatment": mode, "selection": {}, "units": None, "spend": spend,
                 "duration_seconds": draft["duration_seconds"], "queue_id": APOTHECARY, **extra}
        self.prepared = "heal", proof, self.point(*action), frame
        return self.observation(ready=True, job={"id": APOTHECARY, "state": "free"}, **capacity,
                                native_treatment=mode, selection={}, heal_cost=spend,
                                duration_seconds=draft["duration_seconds"], resources={"grain": price[1]},
                                verified_ui=True, **extra)

    def fit_affordable_treatment(self, frame, quote, budget, *, selection=None):
        """Trim the visible tail of the native selection and verify each new total."""
        pages = set()
        while quote[1][0] > budget:
            geometry = self.treatment_geometry(frame, draft=True)
            if not geometry:
                return None
            selected = [(troop, count, y) for troop, ((count, _), y) in geometry.items() if count]
            if not selected:
                signature = frozenset(geometry)
                if signature in pages:
                    return None
                pages.add(signature)
                self.bot.swipe((.54, .64), (.54, .36), 350, verified_frame=frame)
                next_frame = self.bot.wait_for(
                    lambda im: (page := self.treatment_geometry(im, draft=True))
                    and not same_treatment_page(geometry, page), limit=2)
                if next_frame is None:
                    return None
                frame = next_frame
                continue
            troop, count, y = max(selected, key=lambda row: row[2])
            if selection is not None and any(selection.get(name) != amount for name, amount, _ in selected):
                return None
            price = quote[1][0]
            visible = sum(quantity for _, quantity, _ in selected)
            cut = min(count, ((price - budget) * visible + price - 1) // price)
            wanted = count - cut
            frame = self.adjust_treatment_quantity(frame, geometry, troop, wanted, y)
            quote = self.native_treatment_quote(frame) if frame is not None else None
            if quote is None or quote[1][0] >= price:
                return None
            if selection is not None:
                if wanted:
                    selection[troop] = wanted
                else:
                    del selection[troop]
        return (frame, quote) if quote[2] is not None else None

    def treatment_geometry(self, frame, *, draft):
        if frame is not self.treatment_frame:
            self.treatment_frame = frame
            self.treatment_pages.clear()
        if draft in self.treatment_pages:
            return self.treatment_pages[draft]

        verified_title = None

        def is_apothecary():
            nonlocal verified_title
            if verified_title is None:
                verified_title = self.title(frame, "Apothecary")
            return verified_title

        def read_rows(image, scale):
            resolved_names = []

            def resolve_name(y):
                if not is_apothecary():
                    return None
                raw = self.reader.read_fixed_line(image, (617, round(y) - 15, 727, round(y) + 15),
                                                  minimum_score=.88, scale=3)
                label = troop_label(raw) if isinstance(raw, str) else None
                resolved_names.append({"y": float(y), "raw": raw, "label": label})
                return label if label in load_test5_catalog() else None

            tokens = self.reader.read(image, 520, 90, 1380, 597)
            rows = treatment_row_geometry(tokens, draft=draft, clipped_bottom=True, resolve_name=resolve_name)
            self.bot.annotate_decision_frame(frame, f"treatment_rows_{scale}_{'draft' if draft else 'active'}",
                                             rows=rows, tokens=[(text, float(x), float(y)) for text, x, y in tokens
                                                                 if 570 <= x <= 765 or 850 <= x <= 1140],
                                             resolved_names=resolved_names)
            return rows

        rows = read_rows(frame, "primary")
        if rows is None and isinstance(frame, np.ndarray) and frame.shape[1] > 640 and is_apothecary():
            height, width = frame.shape[:2]
            # A second scale on the same frame can disambiguate narrow glyphs.
            # Apply the same row grammar and validate the full roster separately.
            preview = cv2.resize(frame, (640, round(height * 640 / width)), interpolation=cv2.INTER_AREA)
            rows = read_rows(preview, "640")
            self.bot.observe_event("treatment_row_retry", draft=draft, readable=rows is not None)
        self.treatment_pages[draft] = rows
        return rows

    def read_treatment_rows(self, frame, *, draft):
        geometry = self.treatment_geometry(frame, draft=draft)
        return {name: counts for name, (counts, _) in geometry.items()} if geometry else None

    def select_treatment_rows(self, frame, rows, desired):
        for troop, (_, total) in rows.items():
            wanted = desired(troop, total)
            current = self.treatment_geometry(frame, draft=True)
            if not current or troop not in current:
                return None
            (selected, wounded), slider_label_y = current[troop]
            if wounded != total:
                return None
            if selected == wanted:
                continue
            frame = self.adjust_treatment_quantity(frame, current, troop, wanted, slider_label_y)
            if frame is None:
                return None
        return frame

    def adjust_treatment_quantity(self, frame, geometry, troop, wanted, slider_y):
        current, maximum = geometry[troop][0]
        if not 0 <= wanted <= maximum:
            return None
        y = slider_y + 32
        left, right = 853, 1331
        low, high = (left, 0), (right, maximum)
        other_rows = {name: counts for name, (counts, _) in geometry.items() if name != troop}

        def changed(image, previous):
            rows = self.read_treatment_rows(image, draft=True)
            return (rows and rows.get(troop) is not None and rows[troop][1] == maximum
                    and rows[troop][0] != previous
                    and {name: counts for name, counts in rows.items() if name != troop} == other_rows)

        attempted = set()
        for _ in range(4):
            thumb = gold_slider_thumb(frame, self.point, left, right, y)
            if thumb is None or high[0] <= low[0]:
                return None
            x = round(low[0] + (high[0] - low[0]) * (wanted - low[1]) / (high[1] - low[1]))
            if x in attempted:
                break
            attempted.add(x)
            self.bot.swipe(thumb, self.point(x, y), 280, verified_frame=frame)
            next_frame = self.bot.wait_for(lambda image: changed(image, current), limit=3)
            if next_frame is None:
                frame = self.frame()
                rows = self.read_treatment_rows(frame, draft=True)
                if rows != {**other_rows, troop: (current, maximum)}:
                    return None
                break
            frame = next_frame
            current = self.read_treatment_rows(frame, draft=True)[troop][0]
            if current == wanted:
                return frame
            if not low[1] < current < high[1] or not low[0] < x < high[0]:
                return None
            if current < wanted:
                low = (x, current)
            else:
                high = (x, current)
        # A long roster can have more soldiers than slider positions. Use the
        # verified plus control only for a small residual, reading every step.
        if not 0 < wanted - current <= 6:
            return None
        while current < wanted:
            plus = treatment_plus_button(frame, self.point, y)
            if plus is None:
                return None
            self.bot.tap(plus, verified_frame=frame)
            frame = self.bot.wait_for(lambda image: changed(image, current), limit=3)
            if frame is None or self.read_treatment_rows(frame, draft=True)[troop][0] != current + 1:
                return None
            current += 1
        return frame

    def scan_treatment(self, frame, *, draft, complete, desired=None, complete_at_end=None):
        seen = {}
        visited_pages = []
        toward_bottom = True
        confirmed_bottom = False
        last_move_unchanged = False
        max_pages = 8
        for page in range(max_pages):
            geometry = self.treatment_geometry(frame, draft=draft)
            if not geometry:
                self.bot.annotate_decision_frame(frame, "treatment_scroll", page=page, toward_bottom=toward_bottom,
                                                 previous_rows=seen, visible_rows=None, aligned=False)
                return None
            if desired is not None:
                rows = {name: counts for name, (counts, _) in geometry.items()}
                frame = self.select_treatment_rows(frame, rows, desired)
                if frame is None:
                    return None
                geometry = self.treatment_geometry(frame, draft=True)
                if not geometry:
                    return None
            aligned = align_treatment_page(seen, geometry)
            self.bot.annotate_decision_frame(frame, "treatment_scroll", page=page, toward_bottom=toward_bottom,
                                             previous_rows=seen, visible_rows=geometry, aligned=aligned is not None)
            if aligned is None:
                return None
            seen = aligned
            roster = {name: counts for name, (counts, _) in seen.items()}
            if complete(roster):
                return frame, roster
            if page + 1 == max_pages or not self.title(frame, "Apothecary"):
                return None
            if any(same_treatment_page(previous, geometry) for previous in visited_pages):
                if not toward_bottom:
                    positions = sorted(y for _, y in seen.values())
                    contiguous = all(95 <= lower - upper <= 125 for upper, lower in zip(positions, positions[1:]))
                    if (complete_at_end and confirmed_bottom and last_move_unchanged and contiguous
                            and complete_at_end(frame, roster)):
                        return frame, roster
                    return None
                confirmed_bottom = last_move_unchanged
                # The same named rows can move enough to expose a clipped row.
                # Turn only after a verified empty move or positional cycle.
                toward_bottom = False
                visited_pages.clear()
            visited_pages.append(geometry)
            start, end = (.64, .36) if toward_bottom else (.36, .64)
            self.bot.swipe((.54, start), (.54, end), 350, verified_frame=frame)
            changed = self.bot.wait_for(
                lambda im: (observed := self.treatment_geometry(im, draft=draft))
                and not same_treatment_page(geometry, observed), limit=2.5)
            frame = changed if changed is not None else self.frame()
            observed = self.treatment_geometry(frame, draft=draft)
            last_move_unchanged = changed is None and bool(observed) and same_treatment_page(geometry, observed)
        return None

    def open_speedup(self, frame):
        action = self.text(frame, "Speed\\+", (800, 709, 1150, 778))
        if action is None:
            return None
        self.bot.tap(self.point(*action))
        view = self.bot.wait_for(self.reader.treatment_speed_inventory, limit=5)
        if view is not None:
            self.opened = "Treatment Speed+"
        return view

    def close_speedup(self, frame):
        if self.reader.treatment_speed_inventory(frame) is None:
            return None
        self.bot.tap((1217 / 1280, 91 / 720))
        view = self.bot.wait_for(lambda im: self.title(im, "Apothecary")
                                 and self.reader.treatment_speed_inventory(im) is None, limit=4)
        if view is not None:
            self.opened = "Apothecary"
        return view

    def observe_speedup(self):
        settings = self.bot.plan["apothecary"]
        used_items = self.bot.maintenance.totals(self.bot.plan["session_id"])["speedups"]
        if used_items >= settings["speedups"]["max_items_per_session"]:
            return self.observation(reason="owned speedup session cap reached", retry_seconds=90)
        frame = self.open("Apothecary")
        if frame is None or (active := self.reader.active_treatment(frame)) is None:
            return self.observation(reason="no active treatment for owned speedups", retry_seconds=45)
        capacity = self.reader.apothecary_capacity(frame)
        if not capacity or not apothecary_due(settings, capacity["used"], capacity["capacity"]):
            return self.observation(reason="wounds below speedup threshold", retry_seconds=45)
        view = self.open_speedup(frame)
        if view is None:
            return None
        inventory = self.reader.treatment_speed_inventory(view)
        seconds = inventory["remaining_seconds"]
        owned = inventory["visible_items"]
        available = [(item, info) for item, info in owned.items()
                     if info["owned"] > settings["speedups"]["keep_items"] and info["seconds"] + 10 < seconds]
        if not available:
            return self.observation(reason="no eligible owned treatment speedup", retry_seconds=60)
        item, info = max(available, key=lambda entry: entry[1]["seconds"])
        tokens = self.reader.read(view, 218, 73, 1210, 677)
        item_rows = [y for text, x, y in tokens if text.strip() == item and 405 <= x <= 830]
        if len(item_rows) != 1:
            return None
        buttons = [(x, y) for text, x, y in tokens if text.strip() == "Use"
                   and 1030 <= x <= 1160 and 24 <= y - item_rows[0] <= 40]
        if len(buttons) != 1:
            return None
        job = self.busy_job(APOTHECARY, seconds)
        job_id = f"treatment:{active['units']}:{self.bot.now() + seconds:.6f}"
        job["job_id"] = job_id
        details = {"queue_id": APOTHECARY, "job_id": job_id, "item": item, "owned_before": info["owned"],
                   "item_seconds": info["seconds"], "remaining_before": seconds, "active_units": active["units"]}
        self.prepared = "owned_speedup", details, self.point(*buttons[0]), view
        return self.observation(ready=True, **capacity, job=job, uses_owned_item=True, item=item,
                                owned_speedups=info["owned"], item_seconds=info["seconds"],
                                remaining_seconds=seconds, verified_ui=True, active_units=active["units"])

    def observation(self, **fields):
        observed_at = self.bot.now() if "reason" in fields else self.bot.last_frame_at
        return {"observed_at": observed_at, **fields}

    def defer(self, reason, seconds=120):
        return self.observation(reason=reason, retry_seconds=seconds)

    @staticmethod
    def busy_job(queue, seconds):
        return {"id": queue, "state": "busy", "remaining_seconds": seconds, "job_id": "observed:" + queue}

    def observe_training(self, subject):
        if subject not in POSITIONS:
            return self.defer("unrecognized Conscript queue position", 300)
        settings = self.bot.plan["training"]
        quantities = settings.get("quantities", {})
        includes = {troop_key(troop) for troop in settings.get("include", ())}
        excludes = {troop_key(troop) for troop in settings.get("exclude", ())}
        names = {troop_key(troop): troop for troop in quantities}
        preferred = dict.fromkeys([*(troop_key(troop) for troop in settings.get("priorities", ())), *names])
        trained = self.bot.maintenance.totals(self.bot.plan["session_id"])["trained"]
        candidates = [names[key] for key in preferred if key in names
                      and key not in excludes and (not includes or key in includes)]
        if not candidates:
            return self.defer("no eligible named training batch configured", 300)
        candidates = [troop for troop in candidates if troop_key(troop) in TRAINING_QUEUE_PORTRAITS]
        if not candidates:
            return self.defer("no configured troop has a verified Conscript queue portrait", 300)
        remaining = training_units_remaining(settings, trained)
        if remaining == 0:
            return self.defer("training unit cap reached", 300)
        frame = self.open("Barracks")
        if frame is None:
            return self.defer("Barracks screen unavailable")
        troop, card = self.find_training_card(frame, candidates)
        if troop is None:
            return self.defer("configured troop card is unreadable or outside the visible Barracks roster", 180)
        panel = self.open_conscript(self.frame())
        if panel is None:
            return self.defer("Conscript panel was not recognized after opening")
        state = self.reader.conscript_status(panel)
        if state is None:
            return self.defer("individual Conscript queue positions are unreadable")
        running = state["running_slots"]
        snapshot = {"observed_at": self.bot.last_frame_at, "running_slots": running}
        if (job := running.get(subject)) is not None:
            if job["remaining_seconds"] == 0:
                return {**self.defer("training still marked active at zero", 45), "queue_snapshot": snapshot}
            return self.observation(job=self.busy_job(subject, job["remaining_seconds"]), queue_snapshot=snapshot)
        if not state["empty_draft"]:
            return {**self.defer("an unsubmitted training draft is open"), "queue_snapshot": snapshot}
        # An unreadable earlier position could take the draft before an idle one.
        first = next((slot for slot in POSITIONS if slot not in running), None)
        free = first if state["visible_slots"].get(first) == "idle" else None
        if free != subject:
            return {**self.defer(f"game's first verified idle queue is {free or 'unreadable'}, expected {subject}", 180),
                    "queue_snapshot": snapshot}
        quantity = quantities[troop] if remaining is None else min(quantities[troop], remaining)
        if card["training"] is not None:
            return {**self.defer(f"{troop} already has a training batch", 180), "queue_snapshot": snapshot}
        anchor = self.training_reserve_anchor(panel, card["position"], card["stock"])
        self.bot.annotate_decision_frame(panel, "conscript_selector", troop=troop, reserve=card["stock"],
                                         roster_position=card["position"], selector_position=anchor)
        if anchor is None:
            return self.defer("Conscript selector could not be paired with the troop's exact Barracks stock")
        self.bot.mark_workflow_progress(("conscript idle queue", subject))
        selection = self.select_batch(panel, subject, anchor, quantity, stock=card["stock"])
        if selection is None:
            return self.defer("configured troop quantity and designated queue could not be verified in the draft")
        selected, draft = selection
        if (draft["position"], draft["quantity"]) != (subject, quantity):
            return self.defer("configured troop quantity and designated queue could not be verified in the draft")
        if conscript_queue_troop(selected, subject) != troop_key(troop):
            return self.defer(f"the selected Conscript queue portrait could not verify {troop}")
        price = training_quote(self.reader.read(selected, 510, 631, 1225, 776), selected, self.point,
                               read_line=self.reader.read_fixed_line)
        if price is None or not self.gold_confirm(selected):
            return self.defer("exact zero-gold training quote or confirmation button unreadable")
        costs, reserves = price
        details = {"troop": troop, "quantity": quantity, "spend": costs}
        evidence = {"training_duration_seconds": draft["duration_seconds"], "training_stock_before": card["stock"],
                    "training_position": list(card["position"])}
        self.prepared = ("training", {**details, **evidence, "queue_id": subject},
                         (1169 / 1280, 628 / 720), selected)
        return self.observation(ready=True, job={"id": subject, "state": "free"}, preview=details,
                                resources=reserves, stock={troop: card["stock"]}, demand={},
                                verified_ui=True, **evidence)

    def training_reserve_anchor(self, frame, position, stock):
        tokens = self.reader.read(frame, 95, 100, 1395, 573)
        return reserve_near(tokens, position, stock, read_label=lambda *box: self.reader.read(frame, *box))

    def find_training_card(self, frame, candidates):
        if not candidates:
            return None, None
        busy = {}
        for start, end in ((.80, .49), (.49, .80), (None, None)):
            tokens = self.reader.read(frame, 55, 110, 1405, 615)
            for troop in candidates:
                if (card := barracks_card(tokens, troop)) is not None:
                    if card["training"] is None:
                        return troop, card
                    busy[troop] = card
            if start is None or len(busy) == len(candidates):
                break
            marker = barracks_scroll_position(frame)
            if marker is None or not self.title(frame, "Barracks"):
                break
            self.bot.swipe((start, .72), (end, .72), 300)
            changed = self.bot.wait_for(
                lambda im: (position := barracks_scroll_position(im)) is not None and abs(position - marker) > .015,
                limit=3)
            frame = changed if changed is not None else self.frame()
            if not self.title(frame, "Barracks"):
                break
        troop = next((name for name in candidates if name in busy), None)
        return (troop, busy[troop]) if troop is not None else (None, None)

    @staticmethod
    def gold_confirm(frame):
        h, w = frame.shape[:2]
        button = frame[round(h * 606 / 720):round(h * 651 / 720),
                       round(w * 1147 / 1280):round(w * 1192 / 1280)]
        hsv = cv2.cvtColor(button, cv2.COLOR_BGR2HSV)
        return np.count_nonzero(cv2.inRange(hsv, (11, 72, 130), (42, 255, 255))) > hsv.shape[0] * hsv.shape[1] / 4

    def select_batch(self, frame, subject, anchor, quantity, *, stock):
        """Calibrate using actual thumb positions and retain the exact matching draft frame."""
        def next_draft(previous, limit):
            accepted = None

            def changed(im):
                nonlocal accepted
                state = self.reader.conscript_status(im, slider_anchor=anchor)
                draft = state.get("draft") if state else None
                if draft is None or (draft["position"] == subject and draft["quantity"] == previous):
                    return False
                accepted = draft
                return True

            im = self.bot.wait_for(changed, limit=limit)
            if im is None or accepted is None or accepted["position"] != subject:
                return None, None
            self.bot.mark_workflow_progress(("conscript draft", subject, accepted["quantity"]))
            return im, accepted

        def thumb(im):
            return gold_slider_thumb(im, self.point, left, right, y)

        x, y = anchor
        left, right, y = x - 45, x + 136, y - 47
        empty_thumb = thumb(frame)
        if empty_thumb is None:
            return None
        width = self.bot.d.w
        empty_x = int(empty_thumb[0] * width)
        end_x = self.point(right, y)[0]
        self.bot.swipe(empty_thumb, (end_x, empty_thumb[1]), 350, verified_frame=frame)
        frame, draft = next_draft(0, 4)
        if draft is None or draft["quantity"] < quantity:
            return None
        if draft["quantity"] == quantity:
            return frame, draft

        start = thumb(frame)
        if start is None:
            return None
        maximum = (int(start[0] * width), draft["quantity"])
        moved = abs(start[1] - empty_thumb[1]) > 6 / 720 or abs(start[0] - end_x) > .018
        if moved:
            # Opening a draft can move the troop cards and slider rail. Bind
            # the new rail to the very same reserve before calibrating on it.
            relocated = self.training_reserve_anchor(frame, anchor, stock)
            if relocated is None:
                return None
            anchor = relocated
            x, y = anchor
            left, right, y = x - 45, x + 136, y - 47
        rail_floor = int(self.point(left - 16, y)[0] * width) if moved else empty_x
        low, high = (empty_x, 0), maximum
        observed = draft["quantity"]
        for _ in range(3):
            if high[0] <= low[0] or high[1] <= low[1] or maximum[0] - rail_floor < 2:
                return None
            span = (high[0] - low[0]) * (quantity - low[1]) / (high[1] - low[1])
            target = max(rail_floor + 1, min(maximum[0] - 1, round(low[0] + span)))
            if target == int(start[0] * width):
                return None
            self.bot.swipe(start, ((target + .5) / width, start[1]), 280, verified_frame=frame)
            frame, draft = next_draft(observed, 3)
            if draft is None or draft["quantity"] > maximum[1]:
                return None
            if draft["quantity"] == quantity:
                return frame, draft
            start = thumb(frame)
            if start is None:
                return None
            observed = draft["quantity"]
            # The first settled point on a displaced rail replaces the old
            # zero marker. The next move can extend below that old position.
            point = (int(start[0] * width), observed)
            if observed < quantity:
                low = point
            elif moved and (low[1] == 0 or low[1] > quantity):
                low, high = sorted((point, high) if low[1] == 0 else (point, low), key=lambda sample: sample[1])
            else:
                high = point
        return None

    def submit(self, kind, intent):
        ready = self.prepared
        self.prepared = None
        if (ready is None or ready[0] != kind or not self.bot.frame_current or self.bot.last_im is not ready[3]
                or any(intent.get(key) != value for key, value in ready[1].items())):
            raise InputNotInvoked("Maintenance intent no longer matches its prepared controls")
        self.bot.annotate_decision_frame(ready[3], "maintenance_offer", kind=kind, offer=ready[1])
        self.bot.tap(ready[2], mutation=True, verified_frame=ready[3])
        if kind == "recall_speedup":
            self.recall_intent = intent
        if kind == "training":
            self.training_intent = (intent["queue_id"], intent["at"], self.bot.previous_input)
        if kind == "refill" and intent.get("native"):
            self.finish_native_refill(intent)

    def finish_native_refill(self, intent):
        def outcome(im):
            if self.reader.army_auto_confirmation(im, controls=True) is not None:
                return True
            state = self.refill_state(im, intent["commander"])
            return bool(state and state["troop_count"] > intent["troops_before"])

        frame = self.bot.wait_for(outcome, limit=2.5)
        if frame is None:
            return
        controls = self.reader.army_auto_confirmation(frame, controls=True)
        if controls:
            try:
                self.bot.tap(self.point(*controls["OK"]), mutation=True, verified_frame=frame)
            except InputNotInvoked:
                # The first tap already occurred. Keep the durable intent for reconciliation.
                return

    def observe_receipt(self, kind, intent):
        if kind == "recall_speedup":
            return self.owned_recall_receipt(intent)
        if kind == "refill" and intent.get("native_outfit") is True:
            return self.outfit_refill_receipt(intent)
        if kind == "refill" and intent.get("native"):
            frame = self.select_refill_army(intent["commander"])
            if frame is not None:
                def gained(im):
                    state = self.refill_state(im, intent["commander"])
                    return state is not None and state["troop_count"] > intent["troops_before"]

                if not gained(frame):
                    frame = self.bot.wait_for(gained, limit=2.5)
                if (state := self.refill_state(frame, intent["commander"])) is not None:
                    return self.observation(**state)
            return None
        if intent.get("verified_ui") is not True:
            return None
        if kind == "heal":
            return self.heal_receipt(intent)
        if kind == "training":
            return self.training_receipt(intent)
        if kind == "owned_speedup":
            return self.speedup_receipt(intent)
        if kind == "levy":
            return self.levy_receipt(intent)
        return None

    def outfit_refill_receipt(self, intent):
        commander, army = intent["commander"], intent["army_after"]

        def rebuilt(im):
            state = self.refill_state(im, commander)
            return state is not None and state["troop_count"] == sum(army.values())

        if self.opened == "Outfit":
            frame = self.bot.wait_for(rebuilt, limit=3)
        else:
            frame = self.select_refill_army(commander)
        if frame is None or not rebuilt(frame):
            return None
        self.opened = "Army"
        opened = self.open_selected_outfit(frame, commander)
        if opened is None:
            return None
        _, outfit = opened
        stock = troop_counts({label: n for label, n in outfit["visible_reserves"].items() if type(n) is int},
                             "saved Outfit reserves")
        names = {troop_key(label) for label in outfit["positioned_labels"]}
        if names != set(army) or not names <= stock.keys() or not names <= intent["stock_before"].keys():
            return None
        saved_army = {name: intent["stock_before"][name] - stock[name] for name in names}
        if any(count <= 0 for count in saved_army.values()) or sum(saved_army.values()) != sum(army.values()):
            return None
        return self.observation(native_saved=True, commander=commander, in_town=True, army=saved_army, stock=stock)

    def heal_receipt(self, intent):
        frame = self.open("Apothecary")
        if frame is None:
            return None
        active = self.reader.active_treatment(frame)
        if active is None:
            frame = self.bot.wait_for(self.reader.active_treatment, limit=4)
            active = self.reader.active_treatment(frame) if frame is not None else None
        if intent.get("native_treatment"):
            if not active:
                return None
            job = self.busy_job(APOTHECARY, active["remaining_seconds"])
            job.update(job_id=f"apothecary:{intent['at']:.6f}",
                       treatment_display_count=active.get("displayed_numerator") or active["units"])
            return self.observation(job=job, accepted_quote=True)
        if not active or active["remaining_seconds"] < 0:
            return None
        selection = {troop_label(troop): total for troop, total in intent["selection"].items()}
        if None in selection or len(selection) != len(intent["selection"]):
            return None
        result = self.scan_treatment(frame, draft=False, complete=lambda rows: {
            troop: total for troop, (total, _) in rows.items() if total} == selection)
        if result is None:
            return None
        job = self.busy_job(APOTHECARY, active["remaining_seconds"])
        job.update(job_id=f"apothecary:{intent['at']:.6f}", selection=intent["selection"])
        return self.observation(job=job, accepted_quote=True)

    def training_receipt(self, intent):
        frame = self.frame()
        receipt = None

        def submitted(image):
            nonlocal receipt
            if self.title(image, "Barracks"):
                self.opened = "Barracks"
                current = self.bot.previous_input
                same_submit = type(current) is int and self.training_intent == (intent["queue_id"], intent["at"], current)
                if same_submit and self.bot.is_current_frame(image):
                    receipt = self.barracks_training_notice(image, intent, title_verified=True)
                return True
            receipt = self.conscript_receipt(image, intent)
            if receipt is not None:
                self.opened = "Conscript"
            return receipt is not None

        if not submitted(frame) and self.opened == "Conscript":
            frame = self.bot.wait_for(submitted, limit=3)
            if frame is None:
                return None
        if receipt is not None:
            return receipt
        frame = self.open("Barracks") if self.opened != "Barracks" else frame
        if frame is None:
            return None
        card = barracks_card(self.reader.read(frame, 55, 110, 1405, 615), intent["troop"])
        if card is None or card["training"] != intent["quantity"] or card["stock"] != intent["training_stock_before"]:
            return None
        return self.conscript_receipt(self.open_conscript(frame), intent)

    def barracks_training_notice(self, frame, intent, *, title_verified=False):
        """Read Barracks acceptance using a frame bound to the submitted Conscript draft."""
        if self.bot.last_frame_at < intent["at"] or intent.get("verified_ui") is not True:
            return None
        if not title_verified and not self.title(frame, "Barracks"):
            return None
        notice = self.reader.find_text(frame, r"^Conscription begins!$", (565, 392, 901, 441))
        if notice is None:
            return None
        card = barracks_card(self.reader.read(frame, 55, 110, 1405, 615), intent["troop"])
        if card is None or card["training"] != intent["quantity"]:
            return None
        job = self.busy_job(intent["queue_id"], None)
        job.update(job_id=f"{intent['queue_id']}:{intent['at']:.6f}", troop=intent["troop"], quantity=intent["quantity"])
        self.bot.annotate_decision_frame(frame, "barracks_acceptance", job=job, reserves=card["stock"])
        duration = intent.get("training_duration_seconds")
        check_at = intent["at"] + duration if type(duration) is int and duration > 0 else None
        return self.observation(job=job, accepted_quote=True, native_training_notice=True,
                                next_training_check_at=check_at)

    def conscript_receipt(self, con, intent):
        state = self.reader.conscript_status(con) if con is not None else None
        slot = state["running_slots"].get(intent["queue_id"]) if state else None
        if slot is None or slot["remaining_seconds"] <= 0:
            return None
        portrait = conscript_queue_troop(con, intent["queue_id"])
        if portrait is not None and portrait != troop_key(intent["troop"]):
            return None
        roster = self.reader.read(con, 95, 100, 1395, 573)
        anchor = reserve_near(roster, intent["training_position"], intent["training_stock_before"],
                              read_label=lambda *box: self.reader.read(con, *box))
        if anchor is None:
            return None
        x, y = anchor
        left, top, right, bottom = x - 40, y - 82, x + 148, y - 10
        row = [token for token in roster if left <= token[1] <= right and top <= token[2] <= bottom]
        # The native hourglass can appear as a leading glyph in either OCR crop.
        verified_portrait = portrait is not None
        if not verified_portrait or not training_progress_rows(row, verified_portrait=True):
            row = self.reader.read(con, left, top, right, bottom)
        timers = [self.reader.display_seconds(text) for text, _, _ in row]
        if (not training_progress(row, intent["quantity"], verified_portrait=verified_portrait)
                or timers.count(slot["remaining_seconds"]) != 1):
            return None
        job = self.busy_job(intent["queue_id"], slot["remaining_seconds"])
        job.update(job_id=f"{intent['queue_id']}:{intent['at']:.6f}", troop=intent["troop"], quantity=intent["quantity"])
        return self.observation(job=job, accepted_quote=True)

    def speedup_receipt(self, intent):
        if self.opened != "Treatment Speed+":
            frame = self.frame()
            if self.reader.treatment_speed_inventory(frame) is not None:
                frame = self.close_speedup(frame)
            else:
                frame = self.open("Apothecary")
            active = self.reader.active_treatment(frame) if frame is not None else None
            if not active or active["units"] != intent["active_units"] or self.open_speedup(frame) is None:
                return None
        expected = intent["remaining_before"] - intent["item_seconds"]

        def find_receipt(frame):
            inventory = self.reader.treatment_speed_inventory(frame)
            if not inventory or (item := inventory["visible_items"].get(intent["item"])) is None:
                return None
            after = inventory["remaining_seconds"]
            elapsed = self.bot.last_frame_at - intent["at"]
            if (item["owned"] == intent["owned_before"] - 1 and item["seconds"] == intent["item_seconds"]
                    and max(1, expected - 4 * elapsed - 6) <= after <= expected + 2):
                return after
            return None

        after = find_receipt(self.frame())
        if after is None:
            frame = self.bot.wait_for(find_receipt, limit=3)
            after = find_receipt(frame) if frame is not None else None
        if after is None:
            return None
        job = self.busy_job(APOTHECARY, after)
        job["job_id"] = intent["job_id"]
        applied = {"id": f"{intent['job_id']}:{intent['at']:.6f}", "job_id": job["job_id"],
                   "item": intent["item"], "seconds": intent["item_seconds"]}
        return self.observation(job=job, applied=applied, owned_speedups=intent["owned_before"] - 1)
