"""Maintenance driver using the runner's guarded inputs and current Android frame."""

from decimal import Decimal

import cv2
import numpy as np

from control import ControlChanged
from maintenance import apothecary_due
from maintenance_ui import (
    APOTHECARY, POSITIONS, barracks_card, barracks_scroll_position, gold_slider_thumb, reserve_near,
    training_progress, training_quote, treatment_quote, treatment_rows, treatment_slider,
)
from policy import normalized


class GameMaintenance:
    kinds = {"heal", "training", "owned_speedup"}
    one_visit_per_cycle = True

    def __init__(self, bot, point, back):
        self.bot, self.point, self.back = bot, point, back
        self.reader = bot.r
        self.prepared = None
        self.opened = None
        self.partial_at_occupancy = None

    def text(self, frame, label, box):
        return self.reader.find_text(frame, "^" + label + "$", box)

    def title(self, frame, label):
        return self.text(frame, label, (115, 23, 550, 102))

    def frame(self):
        return self.bot.last_im if self.bot.frame_current else self.bot.shot()

    def open(self, label):
        frame = self.frame()
        if self.title(frame, label):
            self.opened = label
            return frame
        if self.title(frame, "Conscript"):
            self.opened = "Conscript"
            if label == "Barracks":
                self.bot.tap(self.back)
                frame = self.bot.wait_for(lambda im: self.title(im, label), limit=4)
                if frame is not None:
                    self.opened = label
                return frame
        box = (750, 155, 1160, 250) if label == "Apothecary" else (105, 750, 360, 819)
        if not self.settlement(frame):
            if not self.bot.go_anchor("home"):
                return None
            enter = self.text(self.bot.last_im, "Enter", (850, 340, 1300, 420))
            if not enter:
                return None
            self.bot.tap(self.point(*enter))
            frame = self.bot.wait_for(lambda im: self.text(im, label, box), limit=5)
            if frame is None:
                return None
        self.opened = "settlement"
        building = self.text(frame, label, box)
        if building is None:
            return None
        x, y = building
        self.bot.tap(self.point(x, y - 75))
        frame = self.bot.wait_for(lambda im: self.title(im, label), limit=5)
        if frame is not None:
            self.opened = label
        return frame

    def settlement(self, frame):
        return self.text(frame, "Main Hall", (600, 168, 900, 263))

    def open_conscript(self, frame):
        button = self.text(frame, "Conscript", (1250, 766, 1425, 815))
        if button is None:
            return None
        self.bot.tap(self.point(button[0], button[1] - 82))
        view = self.bot.wait_for(lambda im: self.title(im, "Conscript"), limit=5)
        if view is not None:
            self.opened = "Conscript"
        return view

    def return_to_sweep(self, check_control):
        check_control()
        frame = self.frame()
        if self.opened is None:
            return self.reader.screen(frame) == "map"
        if self.opened == "Treatment Speed+":
            frame = self.close_speedup(frame)
            if frame is None:
                return False
        if self.opened == "Conscript":
            if not self.title(frame, "Conscript"):
                return self.accept_already_on_map(frame)
            self.bot.tap(self.back)
            frame = self.bot.wait_for(lambda im: self.title(im, "Barracks"), limit=5)
            if frame is None:
                return False
            self.opened = "Barracks"
        if self.opened in ("Apothecary", "Barracks"):
            if not self.title(frame, self.opened):
                return self.accept_already_on_map(frame)
            self.bot.tap(self.back)
            frame = self.bot.wait_for(self.settlement, limit=5)
            if frame is None:
                return False
            self.opened = "settlement"
        if self.opened == "settlement":
            if not self.settlement(frame):
                return self.accept_already_on_map(frame)
            self.bot.tap(self.back)
            if self.bot.wait_for_screen("map", limit=5) is None:
                return False
        self.opened = None
        return True

    def recover_to_sweep(self):
        frame = self.bot.shot()
        if self.reader.treatment_speed_inventory(frame) is not None:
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
        if self.reader.screen(frame) != "map":
            return False
        self.opened = None
        return True

    def observe(self, kind, subject):
        self.prepared = None
        if kind == "heal":
            return self.observe_heal()
        if kind == "training":
            return self.observe_training(subject) or self.observation(
                reason="training screen or exact draft could not be verified", retry_seconds=120)
        if kind == "owned_speedup":
            return self.observe_speedup()
        return None

    def observe_heal(self):
        frame = self.open("Apothecary")
        if frame is None:
            return None
        active = self.reader.active_treatment(frame)
        if active:
            return self.observation(job=self.busy_job(APOTHECARY, active["remaining_seconds"]))
        if self.text(frame, "No wounded soldiers in need of treatment", (700, 381, 1315, 474)):
            return self.observation(reason="no wounded troops displayed", retry_seconds=90)
        settings = self.bot.plan["apothecary"]
        capacity = self.reader.panel_capacity(self.reader.read(frame, 135, 125, 395, 205), decimal=True)
        if not capacity:
            return None
        if not apothecary_due(settings, capacity["used"], capacity["capacity"]):
            return self.observation(reason="wounds below treatment threshold", retry_seconds=90)
        before = self.reader.treatment_draft(frame)
        select = self.text(frame, "Select all", (660, 713, 965, 775))
        if not before or before["grain_cost"] != 0 or select is None:
            # Leave a draft we did not create alone.
            return None
        tokens = self.treatment_tokens(frame)
        wounds = treatment_rows(tokens, draft=True, clipped_bottom=True)
        if not wounds or any(chosen for chosen, _ in wounds.values()):
            return None
        total_visible = sum(total for _, total in wounds.values())
        complete = (0 <= Decimal(str(capacity["used"])) * 100 - total_visible <= len(wounds)
                    and self.partial_at_occupancy != capacity["used"])
        if complete:
            self.bot.tap(self.point(*select))
        else:
            troop, (_, total) = max(wounds.items(), key=lambda row: row[1][1])
            y = treatment_slider(tokens, troop)
            if not total or y is None:
                return None
            left, right = 853, 1331
            start = gold_slider_thumb(frame, self.point, left, right, y)
            if start is None or abs(start[0] - self.point(left, y)[0]) > .02:
                return None
            # Draft a readable batch when the full list extends past the viewport.
            x = left + (right - left) * min(1, 1000 / total)
            self.bot.swipe(start, self.point(x, y), 280)
        frame = self.bot.wait_for(lambda im: (draft := self.reader.treatment_draft(im))
                                  and draft["grain_cost"] > 0, limit=5)
        if frame is None:
            if complete:
                self.partial_at_occupancy = capacity["used"]
            return self.observation(reason="treatment draft cost or duration unreadable", retry_seconds=15)
        draft = self.reader.treatment_draft(frame)
        rows = treatment_rows(self.treatment_tokens(frame), draft=True, clipped_bottom=not complete)
        price = treatment_quote(self.reader.read(frame, 570, 605, 1380, 779))
        action = self.text(frame, "Treat", (990, 709, 1350, 778))
        if not rows or price is None or price[0] != draft["grain_cost"] or action is None:
            return None
        selected = {name: chosen for name, (chosen, _) in rows.items() if chosen}
        if (complete and (selected != {name: total for name, (_, total) in wounds.items()})
                or not complete and (set(selected) != {troop} or rows[troop][1] != total)):
            return self.observation(reason="complete treatment selection could not be verified", retry_seconds=60)
        units = sum(selected.values())
        spend = {"grain": price[0]}
        proof = {"selection": selected, "units": units, "spend": spend,
                 "duration_seconds": draft["duration_seconds"], "queue_id": APOTHECARY}
        self.prepared = "heal", proof, self.point(*action), frame
        return self.observation(ready=True, job={"id": APOTHECARY, "state": "free"}, **capacity,
                                selection=selected, wounded={name: total for name, (_, total) in wounds.items()},
                                heal_cost=spend,
                                duration_seconds=draft["duration_seconds"], resources={"grain": price[1]},
                                verified_ui=True)

    def treatment_tokens(self, frame):
        return self.reader.read(frame, 520, 90, 1380, 597)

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
        capacity = self.reader.panel_capacity(self.reader.read(frame, 135, 125, 395, 205), decimal=True)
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
        return {"observed_at": self.bot.last_frame_at, **fields}

    @staticmethod
    def busy_job(queue, seconds):
        return {"id": queue, "state": "busy", "remaining_seconds": seconds, "job_id": "observed:" + queue}

    def observe_training(self, subject):
        if subject not in POSITIONS:
            return None
        settings = self.bot.plan["training"]
        quantities = settings.get("quantities", {})
        includes = {normalized(troop) for troop in settings.get("include", ())}
        excludes = {normalized(troop) for troop in settings.get("exclude", ())}
        names = {normalized(troop): troop for troop in quantities}
        preferred = dict.fromkeys([*(normalized(troop) for troop in settings.get("priorities", ())), *names])
        frame = self.open("Barracks")
        if frame is None:
            return None
        trained = self.bot.maintenance.totals(self.bot.plan["session_id"])["trained"]
        candidates = [names[key] for key in preferred if key in names
                      and key not in excludes and (not includes or key in includes)]
        troop, card = self.find_training_card(frame, candidates)
        panel = self.open_conscript(self.frame())
        if panel is None or (state := self.reader.conscript_status(panel)) is None:
            return None
        if (job := state["running_slots"].get(subject)) is not None:
            return self.observation(job=self.busy_job(subject, job["remaining_seconds"]))
        free = next((slot for slot in POSITIONS if state["visible_slots"][slot] == "idle"), None)
        if not state["empty_draft"] or free != subject or troop is None:
            return self.observation(reason="designated training queue or verified troop unavailable", retry_seconds=30)
        quantity = min(quantities[troop], settings["max_units"] - sum(trained.values()))
        if quantity <= 0:
            return self.observation(reason="training unit cap reached", retry_seconds=90)
        anchor = reserve_near(self.reader.read(panel, 95, 100, 1395, 573), card["position"], card["stock"])
        if anchor is None or card["training"] is not None:
            return None
        selected = self.select_batch(panel, subject, anchor, quantity)
        state = self.reader.conscript_status(selected) if selected is not None else None
        draft = state.get("draft") if state else None
        if draft is None or (draft["position"], draft["quantity"]) != (subject, quantity):
            return None
        price = training_quote(self.reader.read(selected, 510, 631, 1225, 776), selected, self.point)
        if price is None or not self.gold_confirm(selected):
            return None
        costs, reserves = price
        if any(amount % quantity for amount in costs.values()):
            return None
        details = {"troop": troop, "quantity": quantity, "spend": costs}
        evidence = {"training_duration_seconds": draft["duration_seconds"], "training_stock_before": card["stock"],
                    "training_position": list(card["position"])}
        self.prepared = ("training", {**details, **evidence, "queue_id": subject},
                         (1169 / 1280, 628 / 720), selected)
        return self.observation(ready=True, job={"id": subject, "state": "free"}, preview=details,
                                resources=reserves, stock={troop: card["stock"]}, demand={},
                                recipes={troop: {key: value // quantity for key, value in costs.items()}},
                                verified_ui=True, **evidence)

    def find_training_card(self, frame, candidates):
        if not candidates:
            return None, None
        for start, end in ((.80, .49), (.49, .80), (None, None)):
            tokens = self.reader.read(frame, 55, 110, 1405, 615)
            for troop in candidates:
                if (card := barracks_card(tokens, troop)) is not None:
                    return troop, card
            if start is None:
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
        return None, None

    @staticmethod
    def gold_confirm(frame):
        h, w = frame.shape[:2]
        button = frame[round(h * 606 / 720):round(h * 651 / 720),
                       round(w * 1147 / 1280):round(w * 1192 / 1280)]
        hsv = cv2.cvtColor(button, cv2.COLOR_BGR2HSV)
        return np.count_nonzero(cv2.inRange(hsv, (11, 72, 130), (42, 255, 255))) > hsv.shape[0] * hsv.shape[1] / 4

    def select_batch(self, frame, subject, anchor, quantity):
        """Use the displayed slider. Only an exact, read-back draft can be submitted."""
        x, y = anchor
        left, right, y = x - 45, x + 136, y - 47

        def draft(im):
            state = self.reader.conscript_status(im)
            result = state.get("draft") if state else None
            return result if result and result["position"] == subject else None

        start = gold_slider_thumb(frame, self.point, left, right, y)
        if start is None:
            return None
        self.bot.swipe(start, self.point(right, y), 350)
        frame = self.bot.wait_for(lambda im: draft(im) is not None, limit=4)
        if frame is None:
            return None
        maximum = draft(frame)["quantity"]
        if maximum < quantity:
            return None
        if maximum == quantity:
            return frame
        lower, upper = round(left), round(right)
        target = round(left + (right - left) * quantity / maximum)
        for _ in range(4):
            target = max(lower + 1, min(upper - 1, target))
            start = gold_slider_thumb(frame, self.point, left, right, y)
            end = self.point(target, y)
            if start is None or abs(end[0] - start[0]) < .001 or upper - lower < 2:
                break
            previous = draft(frame)["quantity"]
            self.bot.swipe(start, end, 280)
            frame = self.bot.wait_for(lambda im: (current := draft(im)) is not None
                                      and current["quantity"] != previous, limit=3)
            if frame is None:
                break
            observed = draft(frame)["quantity"]
            if observed == quantity:
                return frame
            if observed > quantity:
                upper = target
            else:
                lower = target
            target = (lower + upper) // 2
        return None

    def submit(self, kind, intent):
        ready = self.prepared
        self.prepared = None
        if (ready is None or ready[0] != kind or not self.bot.frame_current or self.bot.last_im is not ready[3]
                or any(intent.get(key) != value for key, value in ready[1].items())):
            raise ControlChanged("Maintenance intent no longer matches its prepared controls")
        self.bot.tap(ready[2])

    def observe_receipt(self, kind, intent):
        if intent.get("verified_ui") is not True:
            return None
        if kind == "heal":
            return self.heal_receipt(intent)
        if kind == "training":
            return self.training_receipt(intent)
        if kind == "owned_speedup":
            return self.speedup_receipt(intent)
        return None

    def heal_receipt(self, intent):
        frame = self.open("Apothecary")
        if frame is None:
            return None
        active = self.reader.active_treatment(frame)
        if active is None:
            frame = self.bot.wait_for(self.reader.active_treatment, limit=4)
            active = self.reader.active_treatment(frame) if frame is not None else None
        if (not active or intent["units"] not in (active["units"], active.get("displayed_numerator"))
                or not 0 <= active["remaining_seconds"] <= intent["duration_seconds"] + 5):
            return None
        rows = treatment_rows(self.treatment_tokens(frame), draft=False, clipped_bottom=True)
        if not rows or {troop: total for troop, (total, _) in rows.items() if total} != intent["selection"]:
            return None
        job = self.busy_job(APOTHECARY, active["remaining_seconds"])
        job.update(job_id=f"apothecary:{intent['at']:.6f}", selection=intent["selection"])
        return self.observation(job=job, accepted_quote=True)

    def training_receipt(self, intent):
        if self.opened == "Conscript":
            frame = self.bot.wait_for(lambda im: self.title(im, "Barracks"), limit=5)
            if frame is not None:
                self.opened = "Barracks"
        else:
            frame = self.open("Barracks")
        if frame is None:
            return None
        troop = intent["troop"]
        card = barracks_card(self.reader.read(frame, 55, 110, 1405, 615), troop)
        if card is None or card["training"] != intent["quantity"] or card["stock"] != intent["training_stock_before"]:
            return None
        con = self.open_conscript(frame)
        state = self.reader.conscript_status(con) if con is not None else None
        slot = state["running_slots"].get(intent["queue_id"]) if state else None
        if slot is None or not 0 < slot["remaining_seconds"] <= intent["training_duration_seconds"] + 5:
            return None
        anchor = reserve_near(self.reader.read(con, 95, 100, 1395, 573),
                              intent["training_position"], card["stock"])
        if anchor is None:
            return None
        x, y = anchor
        tokens = self.reader.read(con, x - 40, y - 82, x + 148, y - 10)
        matched_timer = any(self.reader.display_seconds(text) == slot["remaining_seconds"] for text, _, _ in tokens)
        if not training_progress(tokens, intent["quantity"]) or not matched_timer:
            return None
        job = self.busy_job(intent["queue_id"], slot["remaining_seconds"])
        job.update(job_id=f"{intent['queue_id']}:{intent['at']:.6f}", troop=troop, quantity=intent["quantity"])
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
