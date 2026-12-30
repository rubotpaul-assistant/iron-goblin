"""The Iron dashboard: the current workout, drawn as a card in the chat.

goblin-dashboard.html is an exact copy of the page built in workshop-dashboard/
in Geoffe-Ga/geoffe-gallinger. Change it there, then copy it here.
"""

from collections.abc import Sequence
from dataclasses import asdict
from importlib.resources import files
from typing import Any

from gym_tracker.service import WorkoutLift

DASHBOARD_TOOL = "iron_goblin_show_dashboard"
PAGE_URI = "ui://iron-goblin/dashboard.html"
PAGE_TYPE = "text/html;profile=mcp-app"
PAGE_META = {"ui": {"prefersBorder": False}}
LINK = "https://geoffe-gallinger.com/workshop/iron-goblin/dashboard/"
TOOL = {
    "name": DASHBOARD_TOOL,
    "title": "Show the dashboard",
    "description": "Show the Iron dashboard: how much of the current workout is done, and which "
    "lift is next. Call this when the person asks to see, open, check on or link it, or asks "
    "where they are in the workout. You may also offer it once in a conversation, in one short "
    "sentence, after a lift is recorded. Wait for a yes, and drop it after a no. If the chat "
    "can't draw the card, give the one-line summary and the link from the result. When the card "
    "shows, don't repeat it in words.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    "annotations": {"readOnlyHint": True},
    "_meta": {"ui": {"resourceUri": PAGE_URI}},
}
_GLYPHS = ("barbell", "kettle", "dumbbell")
_LONGEST = 22
_INTERNAL = {"status", "alternatives"}


def page_html() -> str:
    """Read the bundled page."""
    return files("gym_tracker").joinpath("goblin-dashboard.html").read_text("utf-8")


def dashboard(lifts: Sequence[WorkoutLift]) -> dict[str, Any]:
    """Return what the page draws for the current workout's lifts, in workout order."""
    done = sum(lift.status == "completed" for lift in lifts)
    upcoming = next((i for i, lift in enumerate(lifts) if lift.status == "prescribed"), None)
    if not lifts:
        line = "No workout lined up"
    elif upcoming is not None:
        line = f"{_short(lifts[upcoming].name)} is next"
    elif done == len(lifts):
        line = "All done for this one"
    else:
        line = "Nothing left for this one"
    # Show the lift before the next one too, and stay inside the workout at either end.
    last_start = max(len(lifts) - len(_GLYPHS), 0)
    start = last_start if upcoming is None else min(max(upcoming - 1, 0), last_start)
    main = None
    if lifts:
        label = "lift done" if len(lifts) == 1 else "lifts done"
        main = {"value": f"{done} of {len(lifts)}", "label": label}
    action = {"label": "Past workouts", "say": "Show me my past workouts."}
    if upcoming is not None:
        action = {"label": "Record this lift", "say": "I'd like to record my next lift."}
    return {
        "version": 1,
        "goblin": "iron",
        "empty": not lifts,
        "main": main,
        "line": line,
        "bubbles": [
            {"glyph": glyph, "value": _weight(lift), "label": _short(lift.name)} | _swap(lift)
            for glyph, lift in zip(_GLYPHS, lifts[start:], strict=False)
        ],
        "action": action,
        "link": LINK,
        # What the card's form needs to record the next lift.
        **({} if upcoming is None else {"lift": _next_lift(lifts[upcoming])}),
    }


def summary(data: dict[str, Any]) -> str:
    """Say the same in one line, for a chat that can't draw the card."""
    main = data["main"]
    count = f"{main['value']} {main['label']}. " if main else ""
    return f"{count}{data['line']}. Dashboard: {LINK}"


def _next_lift(lift: WorkoutLift) -> dict[str, Any]:
    """Return the next lift whole, without its state and what it can be swapped for."""
    return {key: value for key, value in asdict(lift).items() if key not in _INTERNAL}


def _swap(lift: WorkoutLift) -> dict[str, Any]:
    """Return what the page needs to swap a lift, if there is another one to swap it for."""
    if not lift.alternatives:
        return {}
    return {
        "swap": {
            "name": lift.name,
            "workout_id": lift.workout_id,
            "prescription_id": lift.prescription_id,
            "exercise_id": lift.exercise_id,
        }
    }


def _weight(lift: WorkoutLift) -> str:
    """Name the weight; a lift with none on record yet is the person's choice."""
    if lift.weight is None:
        return "You pick"
    if not lift.weight:
        return "Body"
    amount = f"{lift.weight:,.3f}".rstrip("0").rstrip(".")
    return _short(f"{amount} {lift.unit}")


def _short(text: str) -> str:
    """Fit text in a bubble, cutting between words where it can."""
    text = " ".join(text.split())
    if len(text) <= _LONGEST:
        return text
    return (text[:_LONGEST].rpartition(" ")[0] or text[: _LONGEST - 1]) + "…"
