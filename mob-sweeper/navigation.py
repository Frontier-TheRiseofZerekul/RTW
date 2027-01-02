"""Verified recovery edges for the native RTA screens."""

from dataclasses import dataclass


@dataclass(frozen=True)
class NavigationView:
    screen: str
    action: str | None = None
    point: tuple | None = None


LOCAL_TITLES = frozenset(("Army", "Apothecary", "Barracks", "Conscript", "Gold Levy", "Outfit"))
LOCAL_BACK_SCENES = frozenset(title.lower() for title in LOCAL_TITLES - {"Conscript"}) | {"settlement"}
MODAL_TITLES = frozenset(("Tip", "Confirm", "Confirmation", "Connection Lost", "Network Error", "Notice"))

# These are settled parent screens with ordinary Back controls. Draft, confirm,
# and unknown screens never supply an exit while a receipt is outstanding.
PENDING_MAINTENANCE_BACK = {"training": "barracks", "heal": "apothecary", "owned_speedup": "apothecary",
                            "refill": "army", "levy": "gold levy"}


PARENT_SCREENS = {
    "search": {"map"},
    "other search": {"map"},
    "search menu": {"map"},
    "armies": {"map", "search", "other search"},
    "reports": {"map", "search", "reports"},
    "battle chart": {"reports"},
    "settlement": {"map", "search"},
    "army": {"settlement"},
    "outfit": {"army"},
    "apothecary": {"settlement"},
    "barracks": {"settlement"},
    "conscript": {"barracks", "conscript exit"},
    "conscript exit": {"barracks"},
    "treatment speedup": {"apothecary"},
    "recall speedup": {"map"},
    "gold levy": {"settlement"},
    "land overview": {"map"},
    "map land card": {"map"},
    "strategic map": {"map", "search"},
}


def conscript_discard(tokens):
    """Find the one button that explicitly discards an unsubmitted Conscript draft."""
    title = [text.strip() for text, x, y in tokens if 630 <= x <= 810 and 220 <= y <= 265]
    # The translucent modal can leave labels at the sides readable from the
    # underlying troop cards. Only centered text belongs to its prompt.
    body = " ".join(text.strip() for text, x, y in sorted(tokens, key=lambda token: token[2])
                    if 630 <= x <= 810 and 348 <= y <= 445)
    cancel = [y for text, x, y in tokens if text.strip() == "Cancel" and 500 <= x <= 690 and 540 <= y <= 600]
    buttons = [(x, y) for text, x, y in tokens if text.strip() == "OK" and 785 <= x <= 945 and 540 <= y <= 600]
    if (title == ["Tip"] and " ".join(body.split()) == "There are units about to be conscripted, exit anyway?"
            and len(cancel) == len(buttons) == 1 and abs(cancel[0] - buttons[0][1]) <= 12):
        return buttons[0]
    return None


def has_modal_title(tokens):
    return any(205 <= y <= 285 and text.strip() in MODAL_TITLES for text, _, y in tokens)


def modal_title(tokens):
    """A generic confirmation can block a route, but it cannot authorize an action."""
    buttons = {text.strip() for text, _, y in tokens if 485 <= y <= 660
               and text.strip() in {"Cancel", "OK", "Confirm", "Reconnect", "Retry", "Yes", "No"}}
    return bool(has_modal_title(tokens) and buttons)


def recognized_recovery_transition(source, destination, changed):
    """Each known action has an expected parent. Unclassified Back must leave the old header."""
    if destination in {"blocked modal", "closing order"} or not changed:
        return False
    if source == "unknown":
        return True
    return destination in PARENT_SCREENS.get(source, ())
