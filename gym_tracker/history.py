"""The Iron history: a year of lifts, drawn as lines on the dashboard page."""

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

from gym_tracker.service import LiftSet

SHOW_HISTORY_TOOL = "iron_goblin_show_history"
LINE = "History for the dashboard page."
# Only the page calls this tool, so chat apps keep it from the assistant.
HISTORY = {
    "name": SHOW_HISTORY_TOOL,
    "title": "Show the history",
    "description": "Return the last 365 days of recorded lifts, as each day's heaviest set. The "
    "dashboard page calls this when its history opens.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
    "_meta": {"ui": {"visibility": ["app"]}},
}
_DAYS = 365
_MOST_LIFTS = 12
_GLYPHS = ("barbell", "dumbbell", "kettle")
_KG_PER_LB = 0.45359237
_CONVERSIONS = {("kg", "lb"): 1 / _KG_PER_LB, ("lb", "kg"): _KG_PER_LB}


def first_day(today: date) -> date:
    """Return the first of the days that the history covers."""
    return today - timedelta(days=_DAYS - 1)


def history(sets: Sequence[LiftSet]) -> dict[str, Any]:
    """Return what the page draws for some performed sets, newest first."""
    lifts: dict[int, list[LiftSet]] = {}
    for performed in sets:
        lifts.setdefault(performed.exercise_id, []).append(performed)
    return {
        "version": 1,
        "goblin": "iron",
        "kind": "lines",
        "series": [
            _series(index, lift) for index, lift in enumerate(list(lifts.values())[:_MOST_LIFTS])
        ],
        # Only the newest lifts are drawn, so the page counts workouts and lifts from these.
        "lifts": len(lifts),
        "days": sorted({performed.day for performed in sets}),
    }


def _series(index: int, sets: Sequence[LiftSet]) -> dict[str, Any]:
    """Draw one lift, keeping the best set of each day it was performed."""
    unit = sets[0].unit if any(performed.weight for performed in sets) else "reps"
    best: dict[str, float] = {}
    for performed in reversed(sets):
        amount = _amount(performed, unit)
        if amount is not None:
            best[performed.day] = max(amount, best.get(performed.day, amount))
    return {
        "id": f"lift-{index + 1}",
        "name": " ".join(sets[0].name.split()),
        "unit": unit,
        "glyph": _GLYPHS[index % len(_GLYPHS)],
        "points": list(best.items()),
    }


def _amount(performed: LiftSet, unit: str) -> float | None:
    """Measure a set in the lift's unit; a unit that can't be converted has no amount."""
    if unit == "reps":
        return performed.reps
    if performed.unit == unit or not performed.weight:
        return performed.weight
    factor = _CONVERSIONS.get((performed.unit, unit))
    return None if factor is None else round(performed.weight * factor, 1)
