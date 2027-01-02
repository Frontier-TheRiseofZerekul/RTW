"""Reconcile exact archived battle reward evidence against a journal snapshot."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

import cv2
import numpy as np

from policy import OUTCOMES, REWARDS, add_total, normalized, reward_totals
from sweeper import Reader, Sweeper, battle_report_rows


def read_selected_report(reader, capture):
    raw = capture.read_bytes()
    frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("the capture is not a readable image")
    rows = battle_report_rows(reader.read(frame, 65, 145, 438, 650))
    selected = [result for y, result in rows if Sweeper.report_highlighted(frame, y)]
    headline = [result for _, result in battle_report_rows(reader.read(frame, 770, 209, 1060, 351),
                                                           left_column=False)]
    if len(selected) != 1 or headline != selected:
        raise ValueError("the selected battle outcome is unreadable")
    return frame, selected[0], hashlib.sha256(raw).hexdigest()


def inspect_saved_report(reader, capture):
    frame, outcome, sha256 = read_selected_report(reader, capture)
    if reader.open_reward_item_tooltip(frame):
        raise ValueError("the open reward item tooltip can cover the battle identity")
    battle = reader.battle_detail(frame)
    if battle is None:
        raise ValueError("the saved battle identity is unreadable")
    rewards, _ = reader.battle_evidence(frame)
    return {**battle, "result": outcome}, rewards, sha256


def reconcile_reward_receipt(journal, battle, rewards, capture_sha256):
    """Return an updated snapshot and newly verified amounts for one exact report."""
    if battle["result"] not in OUTCOMES or not re.fullmatch("[0-9a-f]{64}", capture_sha256):
        raise ValueError("a verified outcome and exact capture SHA-256 are required")
    identity = Sweeper.report_identity(battle)
    matches = [index for index, receipt in enumerate(journal["receipts"])
               if Sweeper.report_identity(receipt) == identity]
    if len(matches) != 1:
        raise ValueError("the archived battle must match one journal receipt")

    index = matches[0]
    receipt = journal["receipts"][index]
    if receipt["result"] != battle["result"]:
        raise ValueError("the archived result disagrees with the journal receipt")

    previous = receipt.get("rewards", {})
    additions = {}
    for key, amount in rewards.items():
        if key not in REWARDS or type(amount) is not int or amount < 0:
            raise ValueError("each supplied reward must be a known field and nonnegative integer")
        known = previous.get(key)
        if known is None:
            additions[key] = amount
        elif type(known) is not int or known != amount:
            raise ValueError(f"the archived {key} amount disagrees with the journal receipt")
    if not additions:
        return journal, {}

    updated = deepcopy(journal)
    saved = updated["receipts"][index]
    saved.setdefault("rewards", {}).update(additions)
    provenance = saved.setdefault("reward_provenance", {})
    for key in additions:
        provenance[key] = {"method": "archived_battle_report", "capture_sha256": capture_sha256}

    session = updated.get("sessions", {}).get(receipt.get("session_id"))
    if session is not None:
        totals = session["totals"]
        totals["rewards"] = reward_totals(totals)
        for key, amount in additions.items():
            tallies = [totals["rewards"][key]]
            if key == "commander_xp":
                tallies.append(totals["commanders"][normalized(receipt["commander"])]["commander_xp"])
            for tally in tallies:
                if tally["unreadable_receipts"] < 1:
                    raise ValueError(f"the session has no unreadable {key} receipt to reconcile")
                tally["unreadable_receipts"] -= 1
                add_total(tally, amount)
    return updated, additions


def main():
    parser = argparse.ArgumentParser(description="Preview verified rewards from saved battle report images.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--journal", type=Path, help="Dispatch journal snapshot to read.")
    mode.add_argument("--inspect-items", action="store_true", help="Inspect labelled item tooltips without a journal.")
    parser.add_argument("captures", type=Path, nargs="+", help="Saved battle report images.")
    settings = parser.parse_args()
    current_path = settings.journal or settings.captures[0]
    try:
        journal = json.loads(current_path.read_text(encoding="utf-8-sig")) if settings.journal else None
        reader = Reader(inference_threads=2)
        results = []
        inspected = set()
        for capture in settings.captures:
            current_path = capture
            if settings.inspect_items:
                frame, outcome, sha256 = read_selected_report(reader, capture)
                if sha256 not in inspected:
                    results.append({"capture_sha256": sha256, "selected_outcome": outcome,
                                    "item": reader.open_reward_item_tooltip(frame)})
                    inspected.add(sha256)
                continue
            battle, rewards, sha256 = inspect_saved_report(reader, capture)
            journal, added = reconcile_reward_receipt(journal, battle, rewards, sha256)
            results.append({"battle": battle, "capture_sha256": sha256, "verified": rewards, "added": added})
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"{current_path}: {exc}\n")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
