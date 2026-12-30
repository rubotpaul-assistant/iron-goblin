"""Which lifts can fill one place in a workout, and in what order.

A place is a category in one orientation, such as a vertical push. A person can mark any
exercise as preferred, less preferred or banned. The mark belongs to their account, so it
never changes what another account is offered.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from gym_tracker.domain import Category, Orientation, movement_key


class Preference(StrEnum):
    """What a person thinks of an exercise. An exercise with no mark sits in between."""

    PREFERRED = "preferred"
    LESS_PREFERRED = "less_preferred"
    BANNED = "banned"


# Common lifts to swap in when an account has nothing else for a place. Iron never plans
# one by itself until the person has recorded it.
LIBRARY: dict[tuple[Category, Orientation], tuple[tuple[str, str], ...]] = {
    (Category.PUSH, Orientation.VERTICAL): (
        ("Machine Shoulder Press", "machine"),
        ("Seated Dumbbell Shoulder Press", "dumbbell"),
        ("Landmine Press", "barbell"),
    ),
    (Category.PULL, Orientation.VERTICAL): (
        ("Neutral-Grip Lat Pulldown", "cable"),
        ("Straight-Arm Pulldown", "cable"),
        ("Assisted Pull-Up", "machine"),
    ),
    (Category.LEGS, Orientation.VERTICAL): (
        ("Leg Press", "machine"),
        ("Goblet Squat", "dumbbell"),
        ("Dumbbell Split Squat", "dumbbell"),
    ),
    (Category.PUSH, Orientation.HORIZONTAL): (
        ("Incline Dumbbell Press", "dumbbell"),
        ("Cable Chest Press", "cable"),
        ("Barbell Bench Press", "barbell"),
    ),
    (Category.PULL, Orientation.HORIZONTAL): (
        ("Chest-Supported Row", "machine"),
        ("Seated Cable Row", "cable"),
        ("Barbell Bent-Over Row", "barbell"),
    ),
    (Category.LEGS, Orientation.HORIZONTAL): (
        ("Hip Thrust", "barbell"),
        ("Romanian Deadlift", "barbell"),
        ("Lying Leg Curl", "machine"),
    ),
}
_RANK = {Preference.PREFERRED: 0, None: 1, Preference.LESS_PREFERRED: 2}


@dataclass(frozen=True)
class LiftChoice:
    """One lift that fits a place. A library lift has no ID until it's put in a workout."""

    name: str
    equipment_type: str
    exercise_id: int | None
    preference: Preference | None
    # False for a library lift that the person never recorded or preferred.
    planned: bool

    @property
    def movement(self) -> str:
        """Identify the lift, whichever of its names it goes by."""
        return movement_key(self.name)


def lift_choices(
    connection: sqlite3.Connection,
    owner_id: int,
    category: Category,
    orientation: Orientation,
    workout_id: int | None = None,
) -> list[LiftChoice]:
    """List the lifts for a place, best first: by preference, then least recently planned.

    Banned lifts and lifts whose equipment is unavailable are left out. Two names for one
    movement count as one lift. A workout can be kept out of its own history.
    """
    rows = connection.execute(
        """SELECT e.id,e.canonical_name,e.equipment_type,e.active,p.preference,
        COALESCE((SELECT MAX(ws.started_at) FROM workout_exercises wx
         JOIN workout_sessions ws ON ws.id=wx.workout_session_id
         WHERE wx.exercise_id=e.id AND ws.user_id=:owner AND wx.status<>'deleted'
         AND ws.id IS NOT :workout),'') AS last_planned
        FROM exercises e
        LEFT JOIN exercise_preferences p ON p.exercise_id=e.id AND p.owner_id=:owner
        WHERE (e.owner_id=:owner OR e.owner_id IS NULL AND e.active=1)
        AND e.category=:category AND e.orientation=:orientation AND NOT EXISTS(
         SELECT 1 FROM exercise_equipment ee JOIN equipment q ON q.id=ee.equipment_id
         WHERE ee.exercise_id=e.id AND ee.required=1 AND q.available=0
         AND (q.owner_id IS NULL OR q.owner_id=e.owner_id))
        ORDER BY e.owner_id IS NULL,e.canonical_name""",
        {
            "owner": owner_id,
            "workout": workout_id,
            "category": category.value,
            "orientation": orientation.value,
        },
    ).fetchall()
    movements: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        movements.setdefault(movement_key(row["canonical_name"]), []).append(row)

    # Lifts that Iron doesn't plan keep the library's order, so swaps always go round the
    # same way, whether or not one was picked before.
    library = [movement_key(name) for name, _ in LIBRARY[category, orientation]]
    ranked: list[tuple[tuple[int, int, str], LiftChoice]] = []
    for movement, names in movements.items():
        marked = next((row for row in names if row["preference"]), None)
        preference = None if marked is None else Preference(marked["preference"])
        if preference is Preference.BANNED:
            continue
        latest = max(row["last_planned"] for row in names)
        # Go by the name the person marked, or else the one they used last.
        row = marked or next(row for row in names if row["last_planned"] == latest)
        choice = LiftChoice(
            row["canonical_name"],
            row["equipment_type"],
            row["id"],
            preference,
            preference is Preference.PREFERRED or any(row["active"] for row in names),
        )
        after = library.index(movement) + 1 if movement in library else len(library) + 1
        order = (0, latest) if choice.planned else (after, "")
        ranked.append(((_RANK[preference], *order), choice))

    # An account's own version of a library lift, banned or not, stands in for it.
    known = {
        movement_key(row["label"])
        for row in connection.execute(
            """SELECT canonical_name AS label FROM exercises WHERE owner_id IS NULL OR owner_id=?
            UNION ALL SELECT alias FROM exercise_aliases WHERE owner_id IS NULL OR owner_id=?""",
            (owner_id, owner_id),
        )
    }
    ranked += [
        (
            (_RANK[None], library.index(movement_key(name)) + 1, ""),
            LiftChoice(name, equipment_type, None, None, False),
        )
        for name, equipment_type in LIBRARY[category, orientation]
        if movement_key(name) not in known
    ]
    ranked.sort(key=lambda entry: entry[0])
    return [choice for _, choice in ranked]


def planned_lift(
    connection: sqlite3.Connection,
    owner_id: int,
    category: Category,
    orientation: Orientation,
    workout_id: int | None = None,
) -> LiftChoice | None:
    """Choose what Iron plans for a place, or None when the account has nothing for it.

    A library lift steps in only when the person banned every lift they had there.
    """
    choices = lift_choices(connection, owner_id, category, orientation, workout_id)
    planned = next((choice for choice in choices if choice.planned), None)
    if planned is not None or not choices:
        return planned
    banned = connection.execute(
        """SELECT 1 FROM exercise_preferences p JOIN exercises e ON e.id=p.exercise_id
        WHERE p.owner_id=? AND p.preference='banned' AND e.category=? AND e.orientation=?""",
        (owner_id, category.value, orientation.value),
    ).fetchone()
    return None if banned is None else choices[0]


def usual_unit(connection: sqlite3.Connection, owner_id: int) -> str:
    """Return the unit that most of an account's exercises use."""
    row = connection.execute(
        """SELECT default_unit FROM exercises WHERE owner_id=?
        GROUP BY default_unit ORDER BY COUNT(*) DESC LIMIT 1""",
        (owner_id,),
    ).fetchone()
    return "lb" if row is None else str(row["default_unit"])


def add_library_lift(connection: sqlite3.Connection, owner_id: int, name: str) -> int:
    """Give an account its own copy of a library lift, in the unit it mostly uses.

    Iron doesn't plan the lift by itself until it's recorded or preferred.
    """
    lift = library_lift(name)
    if lift is None:
        raise ValueError(f"not a library lift: {name}")
    category, orientation, known, equipment_type = lift
    cursor = connection.execute(
        """INSERT INTO exercises(
        canonical_name,category,orientation,equipment_type,default_unit,active,owner_id)
        VALUES(?,?,?,?,?,0,?)""",
        (
            known,
            category.value,
            orientation.value,
            equipment_type,
            usual_unit(connection, owner_id),
            owner_id,
        ),
    )
    return int(cursor.lastrowid or 0)


def alternatives(choices: Sequence[LiftChoice], current: str) -> list[LiftChoice]:
    """List what the current lift can be swapped for, in the order swaps go round."""
    movements = [choice.movement for choice in choices]
    key = movement_key(current)
    after = movements.index(key) + 1 if key in movements else 0
    return [choice for choice in (*choices[after:], *choices[:after]) if choice.movement != key]


def library_lift(name: str) -> tuple[Category, Orientation, str, str] | None:
    """Find a library lift by name: its category, orientation, name and equipment type."""
    for (category, orientation), lifts in LIBRARY.items():
        for known, equipment_type in lifts:
            if movement_key(known) == movement_key(name):
                return category, orientation, known, equipment_type
    return None


def same_movement_ids(
    connection: sqlite3.Connection, owner_id: int, exercise_id: int, *, same_load: bool = True
) -> str:
    """List, as JSON, the exercises that are this one under any of its names.

    With same_load, only those whose weights compare, so one can carry over to the other.
    A mark covers them all.
    """
    rows = connection.execute(
        """SELECT other.id,other.canonical_name,own.canonical_name AS name FROM exercises own
        JOIN exercises other ON other.category=own.category
        AND other.orientation=own.orientation AND (NOT ? OR
         other.equipment_type=own.equipment_type COLLATE NOCASE
         AND other.default_unit=own.default_unit)
        AND (other.owner_id IS NULL OR other.owner_id=?) WHERE own.id=?""",
        (same_load, owner_id, exercise_id),
    ).fetchall()
    return json.dumps(
        [
            row["id"]
            for row in rows
            if row["id"] == exercise_id
            or movement_key(row["canonical_name"]) == movement_key(row["name"])
        ]
    )


def preferences(connection: sqlite3.Connection, owner_id: int) -> list[dict[str, str]]:
    """List the exercises that an account has marked, by name."""
    rows: Iterable[sqlite3.Row] = connection.execute(
        """SELECT e.canonical_name AS exercise,p.preference FROM exercise_preferences p
        JOIN exercises e ON e.id=p.exercise_id WHERE p.owner_id=? ORDER BY e.canonical_name""",
        (owner_id,),
    )
    return [dict(row) for row in rows]
