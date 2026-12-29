"""Record a workout that Iron Goblin did not plan, in the words the person used.

The workout is saved as completed and mixed, which leaves the active workout and the
horizontal and vertical cycle alone. Its sets count like any others when a later
workout is planned.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from gym_tracker.domain import Category, Orientation
from gym_tracker.history_import import (
    MAX_NAME,
    MAX_NOTES,
    UNITS,
    ExerciseClass,
    HistoryExercise,
    HistorySet,
    HistoryWorkout,
    add_exercise,
    insert_exercise,
    insert_workout,
)
from gym_tracker.service import GymError

EARLIEST = date(2000, 1, 1)
MAX_ENTRIES = 20
BODYWEIGHT = "bodyweight"
# Different everyday words for one movement, as name_key writes them.
SAME_MOVEMENT = (frozenset({"airsquat", "bodyweightsquat"}), frozenset({"pressup", "pushup"}))


class UnknownExercise(GymError):
    """No exercise of the account goes by this name."""

    def __init__(self, name: str, known: tuple[str, ...]) -> None:
        super().__init__(f"unknown exercise: {name}")
        self.name = name
        self.known = known


class PossibleDuplicate(GymError):
    """The same sets are already recorded for that day."""

    def __init__(self, exercises: tuple[str, ...], local_date: date) -> None:
        super().__init__(f"already recorded on {local_date}: {', '.join(exercises)}")
        self.exercises = exercises
        self.local_date = local_date


@dataclass(frozen=True)
class UnplannedExercise:
    """One exercise as the person described it. A set's weight is None when they gave none."""

    name: str
    sets: tuple[tuple[int, Decimal | None], ...]
    unit: str | None = None
    reps_left: int | None = None
    new_exercise: ExerciseClass | None = None


@dataclass(frozen=True)
class UnplannedWorkout:
    exercises: tuple[UnplannedExercise, ...]
    local_date: date | None = None
    notes: str = ""


@dataclass(frozen=True)
class _CatalogExercise:
    """An exercise the account can use. It has no ID until it is stored."""

    exercise_id: int | None
    name: str
    classification: ExerciseClass
    unit: str | None


def validate_unplanned_workout(workout: UnplannedWorkout) -> None:
    """Check the values that need no stored state."""
    if not 1 <= len(workout.exercises) <= MAX_ENTRIES:
        raise GymError(f"a workout has between 1 and {MAX_ENTRIES} exercises")
    if len(workout.notes) > MAX_NOTES:
        raise GymError("the notes are too long")
    for exercise in workout.exercises:
        name = exercise.name
        if not name.strip() or len(name) > MAX_NAME:
            raise GymError(f"an exercise name has between 1 and {MAX_NAME} characters")
        if not 1 <= len(exercise.sets) <= MAX_ENTRIES:
            raise GymError(f"{name}: give between 1 and {MAX_ENTRIES} sets")
        if any(reps < 0 for reps, _ in exercise.sets):
            raise GymError(f"{name}: reps must be zero or more")
        weights = [weight for _, weight in exercise.sets if weight is not None]
        if any(not weight.is_finite() or weight < 0 for weight in weights):
            raise GymError(f"{name}: a weight must be zero or more")
        if exercise.unit is not None and exercise.unit not in UNITS:
            raise GymError(f"{name}: the unit is lb or kg")
        if any(weights) and exercise.unit is None:
            raise GymError(f"{name}: say whether the weight is in lb or kg")
        if exercise.reps_left is not None and not 0 <= exercise.reps_left <= 3:
            raise GymError(f"{name}: reps left is 0 to 3, where 3 means three or more")


def record_unplanned_workout(
    connection: sqlite3.Connection,
    owner_id: int,
    workout: UnplannedWorkout,
    *,
    time_zone: ZoneInfo,
    now: datetime | None = None,
    repeat_confirmed: bool = False,
) -> dict[str, Any]:
    """Write one completed workout in the caller's transaction."""
    validate_unplanned_workout(workout)
    logged_at = (now or datetime.now(tz=time_zone)).astimezone(time_zone)
    today = logged_at.date()
    local_date = workout.local_date or today
    if not EARLIEST <= local_date <= today:
        raise GymError(f"the workout date must be between {EARLIEST} and today, {today}")

    catalog = _catalog(connection, owner_id)
    entries = [_entry(catalog, exercise, local_date) for exercise in workout.exercises]
    names = [name_key(exercise.name) for exercise, _ in entries]
    if len(set(names)) != len(names):
        raise GymError("list each exercise once, with all of its sets")
    if not repeat_confirmed:
        repeated = tuple(
            exercise.name
            for exercise, exercise_id in entries
            if exercise_id is not None
            and _is_recorded(connection, owner_id, exercise_id, exercise, local_date)
        )
        if repeated:
            raise PossibleDuplicate(repeated, local_date)

    # Only the day is known for an earlier workout, so it is placed at noon.
    noon = datetime.combine(local_date, time(12), time_zone)
    started_at = logged_at if local_date == today else noon
    workout_id = insert_workout(
        connection,
        owner_id,
        HistoryWorkout(
            source_workout_id=0,
            local_date=local_date,
            orientation="mixed",
            status="completed",
            source="manual",
            progression_eligible=True,
            started_at=started_at,
            completed_at=started_at,
            notes=workout.notes,
            exercises=tuple(exercise for exercise, _ in entries),
        ),
    )
    recorded = []
    for sequence, (exercise, known_id) in enumerate(entries, start=1):
        exercise_id, name = known_id, exercise.name
        if exercise_id is None:
            exercise_id, name = add_exercise(
                connection, owner_id, name, exercise.classification, exercise.sets[0].unit
            )
        prescription_id = insert_exercise(
            connection, workout_id, exercise_id, sequence, exercise, time_zone
        )
        recorded.append(
            {
                "exercise": name,
                "exercise_id": exercise_id,
                "prescription_id": prescription_id,
                "new_exercise": known_id is None,
                "unit": exercise.sets[0].unit,
                "sets": [
                    {"reps": entry.completed_reps, "weight": float(entry.weight)}
                    for entry in exercise.sets
                ],
                "reps_left": exercise.sets[-1].rir,
            }
        )
    connection.execute("UPDATE sync_state SET pending=1 WHERE singleton=1")
    return {
        "ok": True,
        "workout_id": workout_id,
        "status": "completed",
        "local_date": local_date.isoformat(),
        "exercises": recorded,
    }


def name_key(name: str) -> str:
    """Reduce a name so that "push ups", "Pushups" and "Push-Up" are the same."""
    return "".join(word.removesuffix("s") for word in re.findall(r"[^\W_]+", name.casefold()))


def _catalog(connection: sqlite3.Connection, owner_id: int) -> list[tuple[str, _CatalogExercise]]:
    """Pair each name and alias the account can use with its exercise, its own ones first."""
    rows = connection.execute(
        """WITH labels AS (
            SELECT 0 AS is_alias,canonical_name AS label,id AS exercise_id,owner_id FROM exercises
            UNION ALL SELECT 1,alias,exercise_id,owner_id FROM exercise_aliases
        )
        SELECT l.label,e.* FROM labels l JOIN exercises e ON e.id=l.exercise_id
        WHERE (l.owner_id IS NULL OR l.owner_id=?) AND (e.owner_id IS NULL OR e.owner_id=?)
        ORDER BY l.is_alias,l.owner_id IS NULL,e.owner_id IS NULL,e.active DESC,e.id""",
        (owner_id, owner_id),
    ).fetchall()
    return [
        (
            str(row["label"]),
            _CatalogExercise(
                int(row["id"]),
                str(row["canonical_name"]),
                ExerciseClass(
                    Category(row["category"]),
                    Orientation(row["orientation"]),
                    str(row["equipment_type"]),
                ),
                str(row["default_unit"]),
            ),
        )
        for row in rows
    ]


def _find(catalog: list[tuple[str, _CatalogExercise]], name: str) -> _CatalogExercise | None:
    """Try the name as written, then its everyday spellings, then other words for it."""
    written, key = name.strip().casefold(), name_key(name)
    others = next((group for group in SAME_MOVEMENT if key in group), frozenset())
    matches: tuple[Callable[[str], bool], ...] = (
        lambda label: label.casefold() == written,
        lambda label: bool(key) and name_key(label) == key,
        lambda label: name_key(label) in others,
    )
    for matches_label in matches:
        for label, exercise in catalog:
            if matches_label(label):
                return exercise
    return None


def _entry(
    catalog: list[tuple[str, _CatalogExercise]], given: UnplannedExercise, local_date: date
) -> tuple[HistoryExercise, int | None]:
    """Resolve one described exercise, and settle what its missing weights mean."""
    found = _find(catalog, given.name)
    if found is None:
        if given.new_exercise is None:
            known = sorted({exercise.name for _, exercise in catalog}, key=str.casefold)
            raise UnknownExercise(given.name, tuple(known))
        name = " ".join(given.name.split())
        found = _CatalogExercise(None, name, given.new_exercise, None)
    # A missing weight on a barbell is a gap to ask about. Saved as zero, it would lower
    # the next planned weight.
    if found.classification.equipment_type.casefold() != BODYWEIGHT and any(
        weight is None for _, weight in given.sets
    ):
        raise GymError(f"{found.name}: give the weight of every set")
    unit = found.unit or given.unit or "lb"
    if any(weight for _, weight in given.sets) and unit != given.unit:
        raise GymError(f"{found.name} is recorded in {unit}, so convert the weight")
    last = len(given.sets)
    sets = tuple(
        HistorySet(
            set_number=number,
            target_reps=reps,
            completed_reps=reps,
            weight=weight or Decimal(0),
            unit=unit,
            rir=given.reps_left if number == last else None,
            technical_failure=False,
        )
        for number, (reps, weight) in enumerate(given.sets, start=1)
    )
    return HistoryExercise(found.name, found.classification, local_date, sets), found.exercise_id


def _is_recorded(
    connection: sqlite3.Connection,
    owner_id: int,
    exercise_id: int,
    exercise: HistoryExercise,
    local_date: date,
) -> bool:
    """Check whether that day already has the same sets of this exercise."""
    rows = connection.execute(
        """SELECT wx.id,s.completed_reps,s.weight FROM workout_exercises wx
        JOIN workout_sessions ws ON ws.id=wx.workout_session_id
        JOIN sets s ON s.workout_exercise_id=wx.id
        WHERE ws.user_id=? AND wx.exercise_id=?
        AND COALESCE(wx.performed_local_date,ws.local_date)=? ORDER BY wx.id,s.set_number""",
        (owner_id, exercise_id, local_date.isoformat()),
    ).fetchall()
    stored: dict[int, list[tuple[int, float]]] = {}
    for row in rows:
        stored.setdefault(int(row["id"]), []).append((row["completed_reps"], row["weight"]))
    return [(entry.completed_reps, float(entry.weight)) for entry in exercise.sets] in list(
        stored.values()
    )
