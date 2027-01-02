"""Recognition for the maintenance controls visible in the Android client."""

from decimal import Decimal
import re

import cv2
import numpy as np

from maintenance import TRAINING_POSITIONS as POSITIONS
from policy import troop_key
from troop_catalog import load_test5_catalog


NUMBER = r"(?:\d+|\d{1,3}(?:,\d{3})+)"
APOTHECARY = "apothecary"


def count(text):
    return int(text.replace(",", ""))


def balance_floor(text):
    """A suffix is display precision, not an exact balance."""
    exact = re.fullmatch(NUMBER, text)
    if exact:
        return count(exact[0])
    match = re.fullmatch(r"([0-9]+)(?:\.([0-9]+))?([kKmMbB])", text)
    if match is None:
        return None
    whole, decimals, suffix = match.groups()
    scale = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[suffix.lower()]
    digits = len(decimals or "")
    shown = Decimal(whole + ("." + decimals if decimals else "")) * scale
    return max(0, int(shown - Decimal(scale) / (10 ** digits)))


def quote(text):
    match = re.fullmatch(rf"({NUMBER})\s*/\s*(\S+)", text.strip())
    if match is not None and (available := balance_floor(match[2])) is not None:
        return count(match[1]), available
    return None


def unique(rows):
    return rows[0] if len(rows) == 1 else None


def troop_label(text):
    text = re.sub(r"^(?:IL\s+|(?:IV|III|II|I|[ⅠⅡⅢⅣ])\s*)(?=[A-ZÀ-Ö])", "", text.strip())
    if re.fullmatch(r"Guard of(?:\.{2,3}|…)", text, re.IGNORECASE):
        return "guard of the tower"
    return troop_key(text) if re.fullmatch(r"[\w'’ -]+(?:\.{3}|…)?", text) and any(c.isalpha() for c in text) else None


def treatment_command_units(troops):
    """Return the verified weight of named troops, in hundredths of a command point."""
    catalog = load_test5_catalog()
    total = 0
    for name, amount in troops.items():
        key = troop_label(name)
        if (troop := catalog.get(key)) is None:
            return None
        total += amount * troop.command_units
    return total


def treatment_row_geometry(tokens, *, draft, clipped_bottom=False, resolve_name=None):
    """Pair each visible row's name and counts with its vertical position."""
    names = [(name, y) for text, x, y in tokens if 570 <= x <= 765
             and (name := troop_label(text)) is not None]
    amounts = []
    for text, x, y in tokens:
        if not 850 <= x <= 1140:
            continue
        if draft and (match := re.fullmatch(rf"Treat wounded soldiers ({NUMBER})/({NUMBER})", text.strip())):
            amounts.append(((count(match[1]), count(match[2])), y, 30, 62))
        if not draft and (match := re.fullmatch(rf"In treatment ({NUMBER})/({NUMBER})", text.strip())):
            amounts.append(((count(match[1]), count(match[2])), y, 7, 24))
    paired = {}
    for (chosen, total), y, minimum, maximum in amounts:
        candidates = [(name, name_y) for name, name_y in names if minimum <= name_y - y <= maximum]
        if len(candidates) > 1:
            return None
        label, label_y = candidates[0] if candidates else (None, y + (45 if draft else 15))
        if resolve_name is not None and label not in load_test5_catalog():
            label = resolve_name(label_y) if label_y <= 587 else None
        # The last draft row can have a readable count while its name is
        # faded into the footer. Leave it for an overlapping page.
        if label is None and clipped_bottom and (y >= 565 or (draft and y + 45 >= 580)):
            continue
        if label is None or label in paired or not 0 <= chosen <= total:
            return None
        if not draft:
            remaining = unique([count(match[1]) for t, x, ty in tokens
                                if 840 <= x <= 1120 and 21 <= y - ty <= 40
                                and (match := re.fullmatch(rf"Wounded ({NUMBER})", t.strip()))])
            if remaining is None:
                return None
            paired[label] = ((total, remaining), y)
        else:
            paired[label] = ((chosen, total), y)
    return paired or None


def treatment_rows(tokens, *, draft, clipped_bottom=False):
    positions = treatment_row_geometry(tokens, draft=draft, clipped_bottom=clipped_bottom)
    return {name: counts for name, (counts, _) in positions.items()} if positions else None


def same_treatment_page(first, second):
    return first.keys() == second.keys() and all(
        counts == second[name][0] and abs(y - second[name][1]) <= 8
        for name, (counts, y) in first.items()
    )


def align_treatment_page(known, visible):
    """Align a scrolling roster to observed rows and refuse aliases at the same position."""
    shared = known.keys() & visible.keys()
    if known and not shared:
        return None
    shifts = [known[name][1] - visible[name][1] for name in shared]
    shift = sum(shifts) / len(shifts) if shifts else 0
    if any(abs(delta - shift) > 10 for delta in shifts):
        return None
    aligned = dict(known)
    for name, (counts, y) in visible.items():
        if name in known:
            if known[name][0] != counts:
                return None
            continue
        position = y + shift
        if any(abs(position - known_y) < 40 for _, known_y in aligned.values()):
            return None
        aligned[name] = (counts, position)
    return aligned


def treatment_quote(tokens):
    return unique([result for text, x, y in tokens if 980 <= x <= 1150 and 627 <= y <= 656
                   and (result := quote(text)) is not None])


def treatment_slider(tokens, troop):
    labels = [y for text, x, y in tokens if 570 <= x <= 765 and troop_label(text) == troop]
    if len(labels) != 1:
        return None
    return unique([y + 32 for text, x, y in tokens
                   if 850 <= x <= 1140 and 30 <= labels[0] - y <= 62
                   and re.fullmatch(rf"Treat wounded soldiers {NUMBER}/{NUMBER}", text.strip())])


def gold_slider_thumb(frame, point, left, right, y):
    """Find the one vertical gold thumb on the expected slider, in screen fractions."""
    h, w = frame.shape[:2]
    x0, y0 = point(left - 21, y - 31)
    x1, y1 = point(right + 21, y + 31)
    left_px, top_px = max(0, round(x0 * w)), max(0, round(y0 * h))
    image = frame[top_px:min(h, round(y1 * h)), left_px:min(w, round(x1 * w))]
    if image.size == 0:
        return None
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (10, 65, 180), (44, 255, 255))
    _, _, components, centers = cv2.connectedComponentsWithStats(mask)
    rail_y = point(left, y)[1]
    candidates = []
    for (_, _, width, height, area), (x, center_y) in zip(components[1:], centers[1:]):
        screen_y = (center_y + top_px) / h
        if (9 <= width * 1280 / w <= 25 and 28 <= height * 720 / h <= 53
                and area > width * height * .55 and abs(screen_y - rail_y) * 720 <= 13):
            candidates.append(((x + left_px) / w, screen_y))
    return unique(candidates)


def treatment_plus_button(frame, point, y):
    """Locate the plus cross next to the verified treatment slider."""
    height, width = frame.shape[:2]
    center_x, center_y = point(1363, y)
    left, top = round((center_x - 7 / 640) * width), round((center_y - 7 / 360) * height)
    right, bottom = round((center_x + 8 / 640) * width), round((center_y + 8 / 360) * height)
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        return None
    patch = cv2.resize(frame[top:bottom, left:right], (15, 15), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    best = None
    contrast = 24
    for col in range(5, 10):
        for row in range(4, 11):
            square = gray[row - 4:row + 5, col - 4:col + 5]
            arms = (square[4, :3], square[4, 6:], square[:3, 4], square[6:, 4])
            corners = np.concatenate([square[r:r + 3, c:c + 3].ravel() for r in (0, 6) for c in (0, 6)])
            score = min(float(square[4, 4]), *(np.median(arm) for arm in arms)) - np.median(corners)
            if score > contrast:
                contrast = score
                best = ((left + (col + .5) * (right - left) / 15) / width,
                        (top + (row + .5) * (bottom - top) / 15) / height)
    return best


def training_progress_rows(tokens, *, verified_portrait=False):
    prefix = r"(?:[A-Za-z×]\s*)?" if verified_portrait else ""
    return [(count(parts[1]), count(parts[2])) for text, _, _ in tokens
            if (parts := re.fullmatch(rf"{prefix}\+({NUMBER})/({NUMBER})", text.strip()))]


def training_progress(tokens, total, *, verified_portrait=False):
    rows = training_progress_rows(tokens, verified_portrait=verified_portrait)
    return len(rows) == 1 and 0 <= rows[0][0] <= rows[0][1] == total


def barracks_scroll_position(frame):
    """Read the horizontal roster indicator without OCR."""
    h, w = frame.shape[:2]
    left = round(w * 180 / 1280)
    strip = frame[round(h * 684 / 720):round(h * 703 / 720), left:round(w * 1030 / 1280)]
    if strip.size == 0:
        return None
    mask = cv2.inRange(cv2.cvtColor(strip, cv2.COLOR_BGR2HSV), (10, 55, 95), (43, 255, 255))
    _, _, components, centers = cv2.connectedComponentsWithStats(mask)
    return unique([(x + left) / w for (_, _, width, height, area), (x, _) in zip(components[1:], centers[1:])
                   if 68 <= width * 1280 / w <= 90 and 3 <= height * 720 / h <= 10
                   and area >= width * height * .7])


TRAINING_COSTS = {
    "wood": ((570, 680, 677, 720), (566, 698), 0x687AF0E0E1C1C72C, (79, 100, 109)),
    "ore": ((795, 920, 677, 720), (783, 698), 0x7878F9F1F39BC7C7, (86, 86, 85)),
    "grain": ((1030, 1165, 677, 720), (1009, 698), 0x9C18B078D0E08624, (67, 81, 87)),
    "gold": ((575, 680, 729, 770), (568, 746), 0x70F4F6F2F4FCD4F8, (60, 112, 136)),
}

# Test 5 queue portrait verified from the 300-unit draft and the named Guardian Barracks receipt.
TRAINING_QUEUE_PORTRAITS = {"guardian": (0x9B32B2749CFDA0C0, 0x33D2B2E267E7A3E3, (63, 129, 134))}
TRAINING_COMPACT_ICONS = {
    "wood": (0xBCFBF1E0C0C1C226, (81, 100, 111)),
    "ore": (0xBCF8F9F1F1CB879D, (82, 85, 85)),
    "grain": (0x3DF8B8F171C0D48A, (69, 83, 85)),
    "gold": (0xF8E8F4F4F4F4FCF8, (69, 118, 141)),
}
# Identical icon shapes in the native 4K 50-Guardian quote and preceding maximum draft.
TRAINING_NATIVE_ICONS = {
    "wood": (0x6C7B71E0C4C1C64C, (79, 100, 110)),
    "ore": (0x987879F1F38BC698, (85, 86, 86)),
    "grain": (0x7CD8B0F9D0E38838, (69, 83, 89)),
    "gold": (0x70F4F4F6F4E8D4F8, (61, 113, 136)),
}
TRAINING_COST_SEPARATORS = str.maketrans("", "", " ,.")


def conscript_queue_troop(frame, slot):
    """Identify the current troop from the draft's own queue portrait."""
    if slot not in POSITIONS or not isinstance(frame, np.ndarray):
        return None
    row, column = divmod(POSITIONS.index(slot), 2)
    x, y = 50 + column * 198, 588 + row * 50
    h, w = frame.shape[:2]
    portrait = frame[round(y * h / 720):round((y + 34) * h / 720),
                     round(x * w / 1280):round((x + 37) * w / 1280)]
    if portrait.size == 0:
        return None
    gray = cv2.cvtColor(cv2.resize(portrait, (24, 24), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    frequencies = cv2.dct(gray.astype(np.float32))[:8, :8].ravel()[1:]
    shape = int.from_bytes(np.packbits(frequencies > np.median(frequencies)).tobytes(), "big")
    edges = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    structure = int.from_bytes(np.packbits(edges[:, 1:] > edges[:, :-1]).tobytes(), "big")
    color = cv2.cvtColor(cv2.resize(portrait, (12, 12), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2LAB).mean((0, 1))
    return unique([name for name, (expected_shape, expected_structure, expected_color) in TRAINING_QUEUE_PORTRAITS.items()
                   if (shape ^ expected_shape).bit_count() <= 10 and (structure ^ expected_structure).bit_count() <= 12
                   and np.max(np.abs(color - expected_color)) <= 8])


def cost_icon(frame, x, y, point):
    h, w = frame.shape[:2]
    left, top = point(x - 14, y - 14)
    right, bottom = point(x + 14, y + 14)
    crop = frame[round(top * h):round(bottom * h), round(left * w):round(right * w)]
    if crop.size == 0:
        return None
    image = cv2.resize(crop, (9, 8), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    bits = np.packbits((gray[:, 1:] > gray[:, :-1]).ravel())
    return int.from_bytes(bits.tobytes(), "big"), image.mean((0, 1))


def training_resource_icons(frame, point):
    for resource, (_, center, signature, color) in TRAINING_COSTS.items():
        icon = cost_icon(frame, *center, point)
        if icon is None:
            return False
        alternatives = (TRAINING_COMPACT_ICONS[resource], TRAINING_NATIVE_ICONS[resource])
        if not ((icon[0] ^ signature).bit_count() <= 10 and max(abs(icon[1] - color)) <= 23
                or any((icon[0] ^ shape).bit_count() <= 6 and max(abs(icon[1] - tint)) <= 12
                       for shape, tint in alternatives)):
            return False
    return True


def training_quote(tokens, frame, point, *, read_line=None):
    if not any(text.strip() == "Requires" and 540 <= x <= 635 and 627 <= y <= 665
               for text, x, y in tokens):
        return None
    if not training_resource_icons(frame, point):
        # Verify the same icons at the standard game scale when resampling shifts a native hash.
        height, width = frame.shape[:2]
        if width <= 1280:
            return None
        standard = cv2.resize(frame, (1280, round(height * 1280 / width)), interpolation=cv2.INTER_AREA)
        if not training_resource_icons(standard, point):
            return None
    costs, reserves = {}, {}
    for resource, (box, center, _, _) in TRAINING_COSTS.items():
        left, right, top, bottom = box
        text_in_slot = [text for text, x, y in tokens if left <= x <= right and top <= y <= bottom and "/" in text]
        if len(text_in_slot) > 1:
            return None
        wide = text_in_slot[0] if text_in_slot else ""
        value = quote(wide)
        if value is None and read_line is not None:
            # The wide crop can turn a thousands comma into a period. Read that resource's line directly.
            fixed_box = (center[0] + 7, top + 3, right + 20, bottom - 7)
            fixed = read_line(frame, fixed_box, scale=2, minimum_score=.94) or ""
            if wide:
                wide_cost, _, wide_balance = wide.partition("/")
                fixed_cost, _, fixed_balance = fixed.partition("/")
                if (wide_cost.translate(TRAINING_COST_SEPARATORS) != fixed_cost.translate(TRAINING_COST_SEPARATORS)
                        or balance_floor(wide_balance.strip()) != balance_floor(fixed_balance.strip())):
                    return None
            value = quote(fixed)
        if value is None or (resource == "gold" and value[0] != 0):
            return None
        if value[0]:
            costs[resource], reserves[resource] = value
    return (costs, reserves) if costs else None


def conscript_reserve_rows(tokens):
    rows = []
    for text, x, y in tokens:
        if text.strip() != "Reserves":
            continue
        amount = unique([count(value) for value, tx, ty in tokens if 44 <= tx - x <= 155 and abs(ty - y) <= 11
                         and re.fullmatch(NUMBER, value.strip())])
        if amount is not None:
            rows.append(((x, y), amount))
    return rows


def reserve_near(tokens, position, expected, *, read_label=None):
    """Locate the exact reserve when switching views shifts the troop carousel."""
    matches = []
    for text, x, y in tokens:
        if text.strip() != "Reserves":
            continue
        amount = unique([count(value) for value, tx, ty in tokens if 44 <= tx - x <= 155 and abs(ty - y) <= 11
                         and re.fullmatch(NUMBER, value.strip())])
        if amount == expected:
            matches.append((x, y))
    if read_label is not None:
        for text, x, y in tokens:
            merged = re.fullmatch(rf"Reserves\s*({NUMBER})", text.strip())
            if merged is None or count(merged[1]) != expected or abs(x - position[0]) > 165:
                continue
            box = (round(x - 120), round(y - 14), round(x - 5), round(y + 14))
            matches.extend((tx, ty) for label, tx, ty in read_label(*box)
                           if label.strip() == "Reserves" and abs(tx - position[0]) <= 100
                           and box[0] <= tx <= box[2] and box[1] <= ty <= box[3])
    if len(matches) <= 1:
        return unique(matches)
    return unique([point for point in matches if abs(point[0] - position[0]) <= 100])


def barracks_card(tokens, troop):
    name = unique([(x, y) for text, x, y in tokens if troop_label(text) == troop_key(troop)])
    if name is None:
        return None
    x, y = name
    amounts = []
    for text, tx, ty in tokens:
        if not -45 <= tx - x <= 135 or not 12 <= ty - y <= 46:
            continue
        if (match := re.fullmatch(rf"({NUMBER})(?:\s*\+({NUMBER})/({NUMBER}))?", text.strip())) and (
                match[3] is None or 0 <= count(match[2]) <= count(match[3])):
            reserve = count(match[1])
            amounts.append((reserve, count(match[3]) if match[3] else None))
    value = unique(amounts)
    return {"position": name, "stock": value[0], "training": value[1]} if value else None
