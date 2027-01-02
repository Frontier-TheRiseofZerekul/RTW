"""Native proof for the runner's owned-fort Move workflow."""

from forts import FortMoveOrigin, TransferObservation
from policy import normalized, occupied


class NativeFortTransfer:
    def __init__(self, bot, town, point):
        self.bot, self.town, self.point = bot, town, point
        self.reader = bot.r
        self.sources = {}
        self.route_checks = set()
        self.arrival_checks = {}
        self.arrival_names = {}

    def observe_origin(self, commander):
        """Use the exact named Army and native town-only Outfit control as source proof."""
        bot = self.bot
        if (bot.local_home is None or bot.fort_transfers.holds(commander)
                or bot.fort_transfers.station(commander)
                or occupied(bot.journal["marches"], commander=commander)
                or any(order["state"] == "submission_unverified" for order in bot.fort_transfers.active())):
            return None
        self.town.opened = None
        # A home visit may include three verified transitions before the named row is selectable.
        with bot.watch_screen("verify named fort Move origin", 28,
                              failed_evidence=("fort-transfer-origin", {"commander": commander})):
            proof = self.town.inspect_in_town_army(commander)
            if (not isinstance(proof, dict) or proof.get("panel") != "army_in_town"
                    or not proof.get("commander") or normalized(proof["commander"]) != normalized(commander)
                    or not bot.is_current_frame(bot.last_im) or not bot.has_fresh_frame()):
                return None
            source = FortMoveOrigin(commander, tuple(bot.local_home), bot.last_frame_at, bot.revision,
                                    tuple(bot.binding), "native named commander base")
            self.sources[normalized(commander)] = source
            bot.fort_map_base = None
            bot.annotate_decision_frame(bot.last_im, "fort_transfer_source_army", commander=commander,
                                        origin=source.base, keep_for_phase=True)
            bot.retain_decision_evidence("fort-transfer-origin", "native named army and Outfit verified in town",
                                         commander=commander, base=source.base)
        return source

    def origin(self, frame, commander):
        source = self.sources.get(normalized(commander))
        bot = self.bot
        if (source is None or normalized(source.commander) != normalized(commander)
                or source.revision != bot.revision or not bot.is_current_frame(frame)
                or bot.fort_transfers.holds(commander) or bot.fort_transfers.station(commander)
                or occupied(bot.journal["marches"], commander=commander)
                or any(normalized(receipt["commander"]) == normalized(commander)
                       and receipt.get("attempted_at", 0) >= source.observed_at
                       for receipt in bot.journal["receipts"])):
            return None
        return source

    def observations(self, frame, orders):
        """Recognize a native route, or an explicit named garrison on its own fort."""
        route = self.reader.focused_march_route(frame)
        for order in orders:
            commander = order["commander"]
            origin, destination = tuple(order["origin"]), tuple(order["destination"])
            state, seconds, evidence = None, None, None
            matching_route = self.matches_route(route, order)
            if matching_route:
                seconds = self.reader.focused_march_countdown(frame, commander)
                if seconds:
                    state, evidence = "traveling", "native commander transfer route"
            name = self.arrival_names.get(destination)
            if state is None and name is not None:
                named = self.reader.stationed_fort_commander(frame, name, self.bot.local_owner, destination, commander)
                portrait = getattr(self.reader, "stationed_fort_portrait", None)
                if named or matching_route and portrait and portrait(frame, name, self.bot.local_owner, destination):
                    state, evidence = "stationed", "native stationed fort roster"
            if state is not None:
                yield TransferObservation(commander, origin, destination, state, seconds,
                                          self.bot.last_frame_at, tuple(self.bot.binding), evidence)

    @staticmethod
    def matches_route(route, order):
        return bool(route and normalized(route["commander"]) == normalized(order["commander"])
                    and tuple(route["source"]) == tuple(order["origin"])
                    and tuple(route["destination"]) == tuple(order["destination"]))

    def focus_departure(self, frame, order):
        """An otherwise unassigned countdown is a read-only clue, never an order receipt."""
        bot = self.bot
        if (order["id"] in self.route_checks or not bot.is_current_frame(frame)
                or bot.search_scene(frame) != "map" or not self.reader.world_map_menu_visible(frame)):
            return None
        other_portraits = [entry["shortcut_portrait"] for entry in bot.journal["marches"]
                           if entry.get("shortcut_portrait") is not None]
        latest = max(0, order["due_at"] - bot.last_frame_at)
        known = {self.reader.matching_return_shortcut(frame, portrait) for portrait in other_portraits}
        matches = [y for y, remaining in self.reader.march_shortcut_countdowns(frame)
                   if y not in known and abs(remaining - latest) <= 20]
        if len(matches) != 1:
            return None
        self.route_checks.add(order["id"])
        with bot.watch_screen("verify fort Move departure", 7,
                              failed_evidence=("fort-transfer-departure", {"order_id": order["id"]})):
            bot.tap(self.point(58, matches[0]), verified_frame=frame)
            view = bot.wait_for(lambda image: self.matches_route(self.reader.focused_march_route(image), order),
                                limit=3)
            if bot.is_current_frame(view):
                bot.mark_workflow_progress(("native fort Move departure", order["id"]))
                return view
        return None

    def focus_arrival(self, frame, order):
        """At the native ETA, seek exact garrison proof on the owned destination."""
        bot = self.bot
        if not bot.is_current_frame(frame) or bot.now() < self.arrival_checks.get(order["id"], 0):
            return None
        scene = bot.search_scene(frame)
        if not (scene == "map" and self.reader.world_map_menu_visible(frame)
                or scene == "search" and not self.reader.army_order_footer_visible(frame)
                or self.reader.land_overview_title(frame)):
            return None
        base = tuple(order["destination"])
        with bot.watch_screen("verify named fort arrival", 15, progress_seconds=8,
                              failed_evidence=("fort-transfer-arrival", {"order_id": order["id"]})):
            overview = bot.open_owned_fort_list(frame)
            if not bot.is_current_frame(overview):
                return None
            bot.observe_scene(overview, "land overview")
            bot.mark_workflow_progress(("owned fort list for arrival", base))
            catalog = self.reader.owned_fort_catalog(overview, bot.local_owner, bot.local_home)
            names = [row["name"] for row in (catalog or {}).get("visible_forts", ())
                     if row["base"] == base and row["access"] == "owned"]
            if len(names) != 1:
                return None
            self.arrival_names[base] = names[0]
            arrival = bot.focus_owned_fort(overview, base)
            if bot.is_current_frame(arrival):
                bot.annotate_decision_frame(arrival, "fort_arrival_card", order_id=order["id"], base=base)
                bot.retain_decision_evidence("fort-transfer-arrival", "native destination view at transfer ETA",
                                             current_only=True, order_id=order["id"], base=base)
                self.arrival_checks[order["id"]] = bot.now() + 60
                return arrival
        return None
