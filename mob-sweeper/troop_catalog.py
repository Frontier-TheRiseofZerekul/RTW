"""Screen-corroborated Test 5 troop metadata for planning displays."""
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
import json
from pathlib import Path

from policy import troop_key


TEST5_BUILD = "2026.11.28-test-5"
COMMAND_UNITS_PER_POINT = 100


@dataclass(frozen=True)
class CatalogTroop:
    id: int
    name: str
    tier: int
    units_per_command: int
    live_row: int
    app_row: int
    screen: str

    @property
    def command_units(self):
        """Return the cost in hundredths of one displayed command point."""
        return COMMAND_UNITS_PER_POINT // self.units_per_command


@cache
def load_test5_catalog():
    path = Path(__file__).with_name("troop_catalog.test5.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (payload.get("build"), payload.get("command_units_per_point")) != (TEST5_BUILD, COMMAND_UNITS_PER_POINT):
        raise ValueError("Troop catalog build or command scale is unsupported")
    troops = {}
    ids = set()
    for data in payload["troops"]:
        row = CatalogTroop(**data)
        key = troop_key(row.name)
        if (not key or key in troops or row.id in ids or type(row.id) is not int
                or type(row.tier) is not int or not 1 <= row.tier <= 4
                or type(row.units_per_command) is not int or row.units_per_command <= 0
                or COMMAND_UNITS_PER_POINT % row.units_per_command
                or type(row.live_row) is not int or row.live_row < 5
                or type(row.app_row) is not int or row.app_row < 2 or not row.screen):
            raise ValueError("Invalid or duplicate screen-corroborated troop metadata")
        troops[key] = row
        ids.add(row.id)
    return troops


def command_points(units):
    return f"{Decimal(units) / COMMAND_UNITS_PER_POINT:,f}"
