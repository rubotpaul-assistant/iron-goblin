"""Swap a planned lift for another, and remember what a person thinks of an exercise."""

from __future__ import annotations

import sqlite3
from contextlib import suppress
from typing import Any

from gym_tracker.domain import Category, Orientation, movement_key
from gym_tracker.history_import import ExerciseClass, add_exercise
from gym_tracker.lift_choices import (
    Preference,
    library_lift,
    lift_choices,
    other_names,
    same_movement_ids,
)
from gym_tracker.service import (
    GymError,
    GymService,
    WorkoutRecordNotFound,
    WorkoutStateConflict,
    mark_done,
)
from gym_tracker.unplanned_workout import (
    BODYWEIGHT,
    UnknownExercise,
    exercise_catalog,
    find_exercise,
)


class NoOtherLift(GymError):
    """Nothing else fits this place in the workout."""


class UnavailableLift(GymError):
    """The person banned this lift, or its equipment is unavailable."""


def swap_lift(
    service: GymService,
    owner_id: int,
    workout_id: int,
    prescription_id: int,
    expected_exercise_id: int,
    exercise: str | None = None,
) -> dict[str, Any]:
    """Put another lift in the place of one that isn't recorded yet.

    Without a name, the next lift for that place comes up, so repeated swaps go through
    them all and back to the first. The expected exercise makes a repeated call harmless.
    """
    with service.database.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT wx.id,wx.workout_session_id,wx.exercise_id,wx.status,wx.unit,
            ws.status AS workout_status,e.canonical_name,e.category,e.orientation,
            EXISTS(SELECT 1 FROM sets s WHERE s.workout_exercise_id=wx.id) AS has_sets
            FROM workout_exercises wx JOIN workout_sessions ws ON ws.id=wx.workout_session_id
            JOIN exercises e ON e.id=wx.exercise_id WHERE wx.id=? AND ws.id=? AND ws.user_id=?
            AND ws.source='scheduled' AND ws.deleted_at IS NULL""",
            (prescription_id, workout_id, owner_id),
        ).fetchone()
        if row is None:
            raise WorkoutRecordNotFound("workout or prescription not found")
        if (
            row["workout_status"] != "active"
            or row["status"] != "prescribed"
            or row["has_sets"]
            or row["exercise_id"] != expected_exercise_id
        ):
            raise WorkoutStateConflict("workout or prescription has changed")
        return _swap(service, connection, owner_id, row, exercise)


def set_preference(
    service: GymService, owner_id: int, exercise: str, preference: Preference | None
) -> dict[str, Any]:
    """Mark an exercise for one account, or clear its mark.

    A ban also swaps the lift out of the current workout, unless it's already recorded or
    nothing else fits.
    """
    with service.database.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        exercise_id, name = _resolve(connection, owner_id, exercise)
        movement = same_movement_ids(connection, owner_id, exercise_id)
        # Different names for one movement share a mark.
        connection.execute(
            """DELETE FROM exercise_preferences WHERE owner_id=?
            AND exercise_id IN (SELECT value FROM json_each(?))""",
            (owner_id, movement),
        )
        if preference is not None:
            connection.execute(
                "INSERT INTO exercise_preferences(owner_id,exercise_id,preference) VALUES(?,?,?)",
                (owner_id, exercise_id, preference.value),
            )
        swapped = None
        if preference is Preference.PREFERRED:
            mark_done(connection, exercise_id)
        elif preference is Preference.BANNED:
            row = connection.execute(
                """SELECT wx.id,wx.workout_session_id,wx.exercise_id,wx.unit,e.canonical_name,
                e.category,e.orientation FROM workout_exercises wx
                JOIN workout_sessions ws ON ws.id=wx.workout_session_id
                JOIN exercises e ON e.id=wx.exercise_id
                WHERE ws.user_id=? AND ws.status='active' AND ws.source='scheduled'
                AND wx.status='prescribed' AND wx.exercise_id IN (SELECT value FROM json_each(?))
                AND NOT EXISTS(SELECT 1 FROM sets s WHERE s.workout_exercise_id=wx.id)""",
                (owner_id, movement),
            ).fetchone()
            if row is not None:
                with suppress(NoOtherLift):
                    swapped = _swap(service, connection, owner_id, row, None)
        return {
            "ok": True,
            "exercise": name,
            "preference": None if preference is None else preference.value,
            "swapped": swapped,
        }


def _swap(
    service: GymService,
    connection: sqlite3.Connection,
    owner_id: int,
    row: sqlite3.Row,
    wanted: str | None,
) -> dict[str, Any]:
    """Replace one stored prescription, and say what came in and what went out."""
    place = Category(row["category"]), Orientation(row["orientation"])
    workout_id = row["workout_session_id"]
    choices = lift_choices(connection, owner_id, *place, workout_id)
    others = other_names(choices, row["canonical_name"])
    if wanted is None and not others:
        raise NoOtherLift(f"nothing else fits the place of {row['canonical_name']}")
    if wanted is None:
        exercise_id, name = _resolve(connection, owner_id, others[0], row["unit"])
    else:
        exercise_id, name = _named(connection, owner_id, wanted, place, others, row)
    exercise = connection.execute(
        "SELECT default_unit,equipment_type FROM exercises WHERE id=?", (exercise_id,)
    ).fetchone()
    weight = service.next_weight(connection, owner_id, exercise_id, workout_id)
    if weight is None and exercise["equipment_type"].casefold() == BODYWEIGHT:
        weight = 0
    connection.execute(
        "UPDATE workout_exercises SET exercise_id=?,prescribed_weight=?,unit=? WHERE id=?",
        (exercise_id, weight, exercise["default_unit"], row["id"]),
    )
    connection.execute("UPDATE sync_state SET pending=1 WHERE singleton=1")
    mark = connection.execute(
        """SELECT preference FROM exercise_preferences WHERE owner_id=?
        AND exercise_id IN (SELECT value FROM json_each(?))""",
        (owner_id, same_movement_ids(connection, owner_id, row["exercise_id"])),
    ).fetchone()
    return {
        "ok": True,
        "workout_id": workout_id,
        "prescription_id": row["id"],
        "exercise": name,
        "exercise_id": exercise_id,
        "weight": weight,
        "unit": exercise["default_unit"],
        "replaced": {
            "exercise": row["canonical_name"],
            "preference": None if mark is None else mark["preference"],
        },
    }


def _named(
    connection: sqlite3.Connection,
    owner_id: int,
    wanted: str,
    place: tuple[Category, Orientation],
    others: tuple[str, ...],
    row: sqlite3.Row,
) -> tuple[int, str]:
    """Resolve the lift the person asked for, if it fits the place."""
    try:
        exercise_id, name = _resolve(connection, owner_id, wanted, row["unit"])
    except UnknownExercise as error:
        raise UnknownExercise(wanted, others) from error
    if exercise_id == row["exercise_id"]:
        raise GymError(f"{name} is already in the workout")
    found = connection.execute(
        "SELECT category,orientation FROM exercises WHERE id=?", (exercise_id,)
    ).fetchone()
    if (found["category"], found["orientation"]) != place:
        category, orientation = place
        raise GymError(f"{name} isn't a {orientation.value} {category.value} lift")
    allowed = {movement_key(other) for other in (*others, row["canonical_name"])}
    if movement_key(name) not in allowed:
        raise UnavailableLift(f"{name} is banned, or its equipment is unavailable")
    return exercise_id, name


def _resolve(
    connection: sqlite3.Connection, owner_id: int, name: str, unit: str = "lb"
) -> tuple[int, str]:
    """Find an exercise by any of its names, and add a library lift to the account if needed.

    The added lift stays out of planned workouts until it's recorded.
    """
    catalog = exercise_catalog(connection, owner_id)
    known = find_exercise(catalog, name)
    if known is not None and known.exercise_id is not None:
        return known.exercise_id, known.name
    lift = library_lift(name)
    if lift is None:
        names = sorted({exercise.name for _, exercise in catalog}, key=str.casefold)
        raise UnknownExercise(name, tuple(names))
    category, orientation, library_name, equipment_type = lift
    exercise_id, stored_name = add_exercise(
        connection,
        owner_id,
        library_name,
        ExerciseClass(category, orientation, equipment_type),
        unit,
    )
    connection.execute("UPDATE exercises SET active=0 WHERE id=?", (exercise_id,))
    return exercise_id, stored_name
