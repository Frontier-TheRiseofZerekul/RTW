"""Replay the decisions permitted by verified home, fort, and movement observations."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import forts
from unittest.mock import Mock

from control import validate_plan
from forts import BaseSearch, Fort, FortTarget, ReadyArmy, TransferObservation, choose_transfer, transfer_status
from sweeper import Reader, pt


HOME, NORTH, EAST = (20, 20), (20, 25), (25, 20)
BINDING = ("local", "rtw", "display")
REVISION = "current"
TIME = 100.0


def target(coordinates, name="Warg", level=25):
    return FortTarget(coordinates, name, level)


def survey(base, *targets, complete=True):
    return BaseSearch(base, targets, complete, TIME, REVISION, BINDING)


def fort(base, access="owned", slots=2):
    return Fort(base, access, slots, TIME, REVISION, BINDING)


class FortTests(unittest.TestCase):
    def setUp(self):
        self.plan = validate_plan({
            "selection": {"include": ["Balin", "King Aragorn", "Dáin"], "exclude": ["Faramir"]},
            "safety": {"target_commanders": {"Mumakil": {"commanders": ["King Aragorn"]}}},
            "forts": {"enabled": True},
        })
        self.armies = [ReadyArmy(name, HOME, stamina) for name, stamina in (
            ("Balin", 110), ("King Aragorn", 100), ("Dáin", 90), ("Faramir", 140))]
        self.forts = [fort(NORTH), fort(EAST, access="authorized", slots=1)]
        self.searches = [survey(NORTH, target((18, 25))), survey(EAST, target((26, 21)), target((24, 21)))]

    def choose(self, home=None, **kwargs):
        defaults = {"source": home if home is not None else survey(HOME), "forts": self.forts, "surveys": self.searches,
                    "ready": self.armies, "revision": REVISION, "binding": BINDING, "now": TIME + 1, "max_age": 2}
        return choose_transfer(self.plan, **(defaults | kwargs))

    def test_home_capacity_uses_distinct_targets_and_proven_complete_scope(self):
        enough = survey(HOME, target((19, 20)), target((19, 21)), target((19, 22)))
        self.assertIsNone(self.choose(enough))
        duplicate = survey(HOME, target((19, 20)), target((19, 20)), target((19, 21)))
        self.assertEqual(self.choose(duplicate).commander, "Balin")
        self.assertIsNone(self.choose(survey(HOME, complete=False)))
        self.assertIsNone(self.choose(replace(duplicate, observed_at=TIME - 5)))
        self.assertIsNone(self.choose(replace(duplicate, revision="old plan")))

    def test_highest_native_stamina_gets_a_viable_fort_and_other_armies_remain_eligible(self):
        first = self.choose()
        self.assertEqual((first.commander, first.origin, first.destination), ("Balin", HOME, EAST))
        second = self.choose(pending=[first])
        self.assertEqual((second.commander, second.destination), ("King Aragorn", NORTH))
        self.assertEqual(self.choose(pending=[first, second]).commander, "Dáin")
        self.assertIsNone(self.choose(pending=[first, second, self.choose(pending=[first, second])]))

    def test_never_uses_unknown_full_duplicate_or_stale_forts(self):
        for offers in ([fort(NORTH, access="unknown")], [fort(NORTH, slots=None)], [fort(NORTH, slots=0)],
                       [replace(fort(NORTH), observed_at=TIME - 5)], [fort(NORTH), fort(NORTH)], []):
            with self.subTest(offers=offers):
                self.assertIsNone(self.choose(forts=offers))
        self.assertIsNone(self.choose(forts=[fort(NORTH)], surveys=[]))
        self.assertIsNone(self.choose(forts=[fort(NORTH)], surveys=[self.searches[0], self.searches[0]]))
        self.assertIsNone(self.choose(reserved_tiles={(18, 25), (26, 21), (24, 21)}))

    def test_forts_share_mob_restrictions_and_preference(self):
        self.plan["forts"]["preferred"] = ["20,25"]
        self.assertEqual(self.choose().destination, NORTH)
        self.plan["forts"] = {"enabled": True, "excluded": ["25,20"]}
        self.assertEqual(self.choose().destination, NORTH)
        only_mumakil = [survey(NORTH, target((20, 27), "Mûmakil"))]
        self.assertEqual(self.choose(surveys=only_mumakil).commander, "King Aragorn")
        self.assertIsNone(self.choose(surveys=only_mumakil, ready=self.armies[::2]))

    def test_named_and_automatic_fort_armies_use_the_sweep_stamina_rules(self):
        self.plan = validate_plan({
            **self.plan, "session_id": "fort-rules",
            "selection": {"include": ["Balin"], "auto_fill": True, "max_total_commanders": None,
                          "auto": {"min_stamina": 30, "min_troops": 1}},
            "safety": {"difficulty_mode": "Unrestricted"},
        })
        ready = [ReadyArmy("Balin", HOME, 20), ReadyArmy("Dáin", HOME, 25)]
        choice = self.choose(ready=ready)
        self.assertIsNotNone(choice)
        self.assertEqual(choice.commander, "Balin")
        self.assertIsNone(self.choose(ready=[replace(ready[0], stamina=9), ready[1]]))

    def test_named_army_uses_its_own_target_rules_when_surveying_forts(self):
        self.plan = validate_plan({
            **self.plan, "session_id": "fort-rules",
            "selection": {"include": ["Balin"], "auto_fill": True, "max_total_commanders": None,
                          "auto": {"min_troops": 1, "avoid": ["Warg"]}},
            "safety": {"difficulty_mode": "Unrestricted", "min_mob_level": 35, "max_mob_level": 45},
            "sweep": [{"commander": "Balin", "min_level": 25, "max_level": 25}],
        })
        ready = [ReadyArmy("Balin", HOME, 20), ReadyArmy("Dáin", HOME, 40)]
        choice = self.choose(ready=ready)
        self.assertIsNotNone(choice)
        self.assertEqual(choice.commander, "Balin")
        self.assertIsNone(self.choose(ready=ready[1:]))

    def test_transfer_receipt_requires_exact_native_route_and_station_location(self):
        transfer = self.choose()
        observed = TransferObservation("Balin", HOME, EAST, "traveling", 60, TIME + 1, BINDING,
                                       evidence="native commander transfer route")
        check = lambda evidence: transfer_status(transfer, evidence, attempted_at=TIME, now=TIME + 1, max_age=2)
        self.assertEqual(check(observed), "traveling")
        self.assertIsNone(check(replace(observed, state="stationed", remaining_seconds=None)))
        stationed = replace(observed, state="stationed", remaining_seconds=None, evidence="native stationed fort roster")
        self.assertEqual(check(stationed), "stationed")
        for wrong in (replace(observed, destination=NORTH), replace(observed, commander="Dáin"),
                      replace(observed, remaining_seconds=0), replace(observed, observed_at=TIME - 1),
                      replace(observed, binding=("other",)), replace(observed, state="returning")):
            self.assertIsNone(check(wrong))

    def test_generic_march_and_unsourced_station_claim_are_not_transfer_proof(self):
        transfer = self.choose()
        generic = TransferObservation("Balin", HOME, EAST, "traveling", 60, TIME + 1, BINDING)
        cached = replace(generic, state="stationed", remaining_seconds=None)
        for observation in generic, cached:
            with self.subTest(state=observation.state):
                self.assertIsNone(transfer_status(transfer, observation, attempted_at=TIME, now=TIME + 1, max_age=2))

    def test_native_transfer_reservations_survive_restart_and_only_hold_the_named_army(self):
        destination = (501, 1013)
        move = replace(self.choose(), destination=destination)
        selected = forts.FortMoveQuote((.94, .91), 5135, 20, 150)
        offer = fort(destination, slots=1)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fort_transfers.json"
            journal = forts.FortTransferJournal(path, BINDING)
            move_id = journal.begin(move, offer, selected, "session", TIME)
            self.assertIsNotNone(move_id)
            journal = forts.FortTransferJournal(path, BINDING)
            self.assertTrue(journal.holds("balin"))
            self.assertFalse(journal.holds("Dáin"))
            self.assertEqual(journal.reserved_stamina("session"), 20)
            self.assertIsNone(journal.begin(move, offer, selected, "session", TIME + 1))
            self.assertIsNone(journal.begin(replace(move, commander="Dáin"), offer, selected, "session", TIME + 1))
            self.assertIsNotNone(journal.begin(replace(move, commander="Dáin", destination=NORTH),
                                               fort(NORTH), selected, "session", TIME + 1))
            other_device = forts.FortTransferJournal(path, ("elsewhere", "rtw", "display"))
            self.assertFalse(other_device.holds("Balin"))

    def test_native_transfer_checks_route_receipt_and_never_infers_arrival_from_eta(self):
        move = self.choose()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fort_transfers.json"
            journal = forts.FortTransferJournal(path, BINDING)
            move_id = journal.begin(move, fort(EAST), forts.FortMoveQuote((.94, .91), 60, 20, 150), "session", TIME)
            route = TransferObservation(move.commander, HOME, EAST, "traveling", 58, TIME + 2, BINDING,
                                        "native commander transfer route")
            for wrong in (replace(route, origin=NORTH), replace(route, destination=NORTH), replace(route, binding=()),
                          replace(route, evidence=None), replace(route, observed_at=TIME)):
                self.assertFalse(journal.observe(wrong, TIME + 2, 1.5))
            self.assertTrue(journal.observe(route, TIME + 2, 1.5, frame_id=4))
            self.assertFalse(journal.observe(route, TIME + 2, 1.5))
            journal.expire(TIME + 62)
            self.assertEqual(journal.orders()[0]["state"], "arrival_unknown")
            journal = forts.FortTransferJournal(path, BINDING)
            self.assertTrue(journal.holds(move.commander))
            self.assertFalse(journal.holds("King Aragorn"))
            self.assertFalse(journal.observe(replace(route, observed_at=TIME + 62, state="stationed",
                                                     remaining_seconds=None), TIME + 62, 1.5))
            arrived = replace(route, observed_at=TIME + 63, state="stationed", remaining_seconds=None,
                              evidence="native stationed fort roster")
            self.assertTrue(journal.observe(arrived, TIME + 63, 1.5, frame_id=8))
            journal = forts.FortTransferJournal(path, BINDING)
            self.assertFalse(journal.holds(move.commander))
            self.assertEqual(journal.orders()[0]["state"], "stationed")
            self.assertEqual(journal.orders()[0]["route_receipt"]["frame_id"], 4)
            self.assertEqual(journal.orders()[0]["stationed_receipt"]["frame_id"], 8)
            self.assertEqual(journal.orders()[0]["id"], move_id)
            self.assertEqual(journal.reserved_stamina("session"), 20)

    def test_only_proven_non_invocation_releases_a_prepared_native_transfer(self):
        move = self.choose()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fort_transfers.json"
            journal = forts.FortTransferJournal(path, BINDING)
            move_id = journal.begin(move, fort(EAST), forts.FortMoveQuote((.94, .91), 60, 20, 150), None, TIME)
            journal.not_invoked(move_id)
            journal = forts.FortTransferJournal(path, BINDING)
            self.assertFalse(journal.holds(move.commander))
            self.assertEqual(journal.orders()[0]["state"], "not_invoked")
            self.assertEqual(journal.reserved_stamina(None), 0)

    def test_fort_settings_are_opt_in_and_cannot_request_settlement_relocation(self):
        self.plan.pop("forts")
        self.assertIsNone(self.choose())
        for invalid in ({"relocate_settlement": True}, {"enabled": "true"}, {"preferred": ["Fort 1"]},
                        {"preferred": ["20,25"], "excluded": ["20, 25"]}, {"minimum_fort_targets": 0}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate_plan({**self.plan, "forts": invalid})

    def test_land_overview_uses_only_the_single_native_counter(self):
        reader = Mock()
        frame = object()
        reader.read.return_value = [("159/195", 840, 83), ("100", 750, 90)]
        self.assertEqual(Reader.land_overview_entry(reader, frame), pt(840, 83))
        reader.read.return_value.extend([("4/5", 912, 90)])
        self.assertIsNone(Reader.land_overview_entry(reader, frame))
        reader.read.return_value = [("196/195", 840, 83)]
        self.assertIsNone(Reader.land_overview_entry(reader, frame))
