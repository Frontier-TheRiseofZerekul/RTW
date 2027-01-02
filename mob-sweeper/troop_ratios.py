"""Exact-capacity troop mixes selected against a percentage target."""
from dataclasses import dataclass
from decimal import Decimal
from math import gcd

from control import text
from policy import troop_key


RATIO_BASES = ("headcount", "command")
BASIS_POINTS = 10_000
MAX_SEARCH_OPTIONS = 12_000


def ratio_shares(ratios):
    if not isinstance(ratios, dict):
        raise ValueError("troops.ratios must be an object of troop percentages")
    shares = {}
    for name, percent in ratios.items():
        text(name, "troops.ratios")
        key = troop_key(name)
        if key in shares:
            raise ValueError("troops.ratios repeats a troop type")
        if type(percent) not in (int, float) or not 0 < percent <= 100:
            raise ValueError("troop percentages must be numbers greater than 0 and at most 100")
        points = Decimal(str(percent)) * 100
        if points != int(points):
            raise ValueError("troop percentages allow at most two decimal places")
        shares[key] = int(points)
    if shares and sum(shares.values()) != BASIS_POINTS:
        raise ValueError("troop percentages must add to exactly 100")
    return shares


def ratio_mix_details(policy, final, costs):
    names = map(troop_key, policy["ratios"])
    actual = {name: final.get(name, 0) for name in names}
    return {"basis": policy.get("ratio_basis", "headcount"), "requested_percent": policy["ratios"],
            "final_units": actual, "final_command": {name: count * costs[name] for name, count in actual.items()}}


@dataclass(frozen=True)
class RatioRow:
    name: str
    cost: int
    low: int
    high: int
    step: int
    target: int

    def nearest(self, low, high):
        """Yield admissible whole quantities in increasing scaled rounding error."""
        right = max(low, min(high + 1, self.target // self.step + 1))
        left = right - 1
        while left >= low or right <= high:
            left_error = self.target - left * self.step
            right_error = right * self.step - self.target
            if right > high or (left >= low and left_error <= right_error):
                yield left, left_error
                left -= 1
            else:
                yield right, right_error
                right += 1


def allocate_ratio(shares, basis, capacity, army, available, costs, budget):
    if any(count and name not in shares for name, count in army.items()):
        raise ValueError("existing army contains a troop outside the ratio; refill cannot remove it")
    if any(costs.get(name, 0) <= 0 for name in shares):
        raise ValueError("missing verified command cost for a ratio troop")
    weighted_cost = sum(shares[name] * costs[name] for name in shares)
    max_units = sum(army.values()) + budget
    rows = []
    for name, share in shares.items():
        cost = costs[name]
        held = army.get(name, 0)
        low = max(held, 1)
        high = min(held + available.get(name, 0), capacity // cost, max_units)
        if low > high:
            raise ValueError(f"insufficient capacity or eligible stock for ratio troop {name}")
        # In headcount mode the weighted average determines the ideal total
        # headcount. In command mode each unit contributes its own command cost.
        step = weighted_cost if basis == "headcount" else BASIS_POINTS * cost
        rows.append(RatioRow(name, cost, low, high, step, share * capacity))
    rows.sort(key=lambda row: (row.high - row.low, row.name))
    quantities = closest_mix(rows, capacity, max_units)
    return {row.name: quantity - army.get(row.name, 0) for row, quantity in zip(rows, quantities)
            if quantity > army.get(row.name, 0)}


def closest_mix(rows, capacity, max_units):
    # Suffix bounds describe the best possible rounding error and command range
    # before the remaining integer quantities have been chosen.
    bounds = [(0, 0, 0, 0, 0)] * (len(rows) + 1)
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        low_cmd, high_cmd, low_units, divisor, min_error = bounds[i + 1]
        bounds[i] = (low_cmd + row.low * row.cost, high_cmd + row.high * row.cost, low_units + row.low,
                     gcd(divisor, row.cost) if row.high > row.low else divisor,
                     min_error + next(row.nearest(row.low, row.high))[1])

    min_command, _, min_units, _, _ = bounds[0]
    # With the fewest allowed units assigned, the highest-cost extras give a
    # tight upper bound on how much command the remaining unit budget can fill.
    remaining = max_units - min_units
    max_command = min_command
    for row in sorted(rows, key=lambda row: -row.cost):
        extra = max(0, min(remaining, row.high - row.low))
        max_command += extra * row.cost
        remaining -= extra
    if min_units > max_units or not min_command <= capacity <= max_command:
        raise ValueError("ratio cannot fill exact command capacity within stock, reserves and refill budget")

    best = None
    best_error = float("inf")

    def options(i, command, units, error):
        min_cmd, max_cmd, min_count, divisor, least_error = bounds[i]
        excess = command - min_cmd
        if (not min_cmd <= command <= max_cmd or units < min_count or error + least_error >= best_error
                or (excess % divisor if divisor else excess)):
            return
        row = rows[i]
        suffix_min, suffix_max, suffix_units, _, suffix_error = bounds[i + 1]
        low = max(row.low, (command - suffix_max + row.cost - 1) // row.cost)
        high = min(row.high, (command - suffix_min) // row.cost, units - suffix_units)
        if low > high:
            return
        for quantity, row_error in row.nearest(low, high):
            total_error = error + row_error
            if total_error + suffix_error >= best_error:
                break
            yield quantity, command - quantity * row.cost, units - quantity, total_error

    picked = [0] * len(rows)
    stack = [options(0, capacity, max_units, 0)]
    checked = 0
    while stack:
        i = len(stack) - 1
        choice = next(stack[-1], None)
        if choice is None:
            stack.pop()
            continue
        checked += 1
        if checked > MAX_SEARCH_OPTIONS:
            raise ValueError("ratio search limit reached before the closest feasible mix could be verified")
        picked[i], command, units, error = choice
        if i + 1 == len(rows):
            best = picked.copy()
            best_error = error
        else:
            stack.append(options(i + 1, command, units, error))
    if best is None:
        raise ValueError("ratio cannot fill exact command capacity within stock, reserves and refill budget")
    return best
