"""Archived reward reconciliation tests without a running game."""
from copy import deepcopy
import unittest
from unittest.mock import Mock, patch

from policy import metrics, record_metrics
from reward_replay import inspect_saved_report, reconcile_reward_receipt


class RewardReplayTests(unittest.TestCase):
    capture_hash = "a" * 64

    def setUp(self):
        battle = {"commander": "Dáin Ironfoot", "coordinates": [314, 159], "level": 45,
                  "reported_at": 1798887624, "result": "victory"}
        receipt = {**battle, "binding": ["test"], "session_id": "current", "cost": 20,
                   "rewards": {"grain": 15000}, "attempted_at": 1798887446}
        totals = metrics()
        record_metrics(totals, receipt)
        self.battle = battle
        self.journal = {"receipts": [receipt], "sessions": {"current": {"totals": totals}},
                        "pending": {"other": True}, "marches": [{"different": True}]}

    def test_rewards_enrich_exact_receipt_once_with_capture_provenance(self):
        original = deepcopy(self.journal)
        observed = {"grain": 15000, "wood": 15000, "gold": 1000, "commander_xp": 72114}
        updated, added = reconcile_reward_receipt(self.journal, self.battle, observed, self.capture_hash)
        self.assertEqual(self.journal, original)
        self.assertEqual(added, {"wood": 15000, "gold": 1000, "commander_xp": 72114})
        saved = updated["receipts"][0]
        self.assertEqual(saved["rewards"], observed)
        provenance = {"method": "archived_battle_report", "capture_sha256": self.capture_hash}
        self.assertEqual(saved["reward_provenance"], dict.fromkeys(added, provenance))
        self.assertEqual(updated["pending"], original["pending"])
        self.assertEqual(updated["marches"], original["marches"])

        same, added_again = reconcile_reward_receipt(updated, self.battle, observed, self.capture_hash)
        self.assertEqual((same, added_again), (updated, {}))
        totals = same["sessions"]["current"]["totals"]
        self.assertEqual((totals["completed"], totals["spent_stamina"]), (1, 20))
        self.assertEqual(totals["rewards"]["wood"], {"known_total": 15000, "verified_receipts": 1, "unreadable_receipts": 0})
        self.assertEqual(totals["commanders"]["dain ironfoot"]["commander_xp"],
                         {"known_total": 72114, "verified_receipts": 1, "unreadable_receipts": 0})

    def test_open_item_tooltip_cannot_credit_a_report_with_covered_attacker(self):
        reader = Mock()
        reader.open_reward_item_tooltip.return_value = {"type": "mathom_medal", "tile": 3, "amount": None}
        with patch("reward_replay.read_selected_report", return_value=(object(), "victory", self.capture_hash)):
            with self.assertRaisesRegex(ValueError, "cover the battle identity"):
                inspect_saved_report(reader, "medal.png")
        reader.battle_detail.assert_not_called()
        reader.battle_evidence.assert_not_called()

    def test_replay_refuses_changed_identity_or_existing_amount(self):
        for key, value in (("coordinates", [314, 158]), ("reported_at", 1798887625), ("level", 40),
                           ("commander", "Isildur"), ("result", "defeat")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                reconcile_reward_receipt(self.journal, {**self.battle, key: value}, {"wood": 15000}, self.capture_hash)
        self.journal["receipts"][0]["rewards"]["gold"] = 0
        original = deepcopy(self.journal)
        with self.assertRaisesRegex(ValueError, "gold"):
            reconcile_reward_receipt(self.journal, self.battle, {"wood": 15000, "gold": 1000}, self.capture_hash)
        self.assertEqual(self.journal, original)

    def test_replay_refuses_ambiguous_journal_or_conflicting_aggregate(self):
        original = deepcopy(self.journal)
        ambiguous = deepcopy(self.journal)
        ambiguous["receipts"].append({**ambiguous["receipts"][0], "binding": ["different"]})
        with self.assertRaisesRegex(ValueError, "one journal receipt"):
            reconcile_reward_receipt(ambiguous, self.battle, {"wood": 15000}, self.capture_hash)
        self.journal["sessions"]["current"]["totals"]["rewards"]["wood"]["unreadable_receipts"] = 0
        with self.assertRaisesRegex(ValueError, "unreadable wood"):
            reconcile_reward_receipt(self.journal, self.battle, {"wood": 15000}, self.capture_hash)
        self.assertEqual(self.journal["receipts"], original["receipts"])
