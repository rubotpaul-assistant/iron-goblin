"""Import performed strength history exported from another Iron Goblin store.

Each source workout is written once per account and source label. The ledger
row in ``strength_history_imports`` makes a rerun return the original workout
instead of a duplicate, and refuses a rerun whose values have changed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from gym_tracker.domain import Category, Orientation
from gym_tracker.service import PACIFIC, GymError, GymService, WorkoutRecordNotFound

OPERATION = "import_history_workout"
SOURCE_LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MAX_SQLITE_INTEGER = 2**63 - 1
MAX_CSV_ROWS = 10_000
MAX_NOTES = 2_000
MAX_NAME = 100
UNITS = frozenset({"lb", "kg"})
WORKOUT_STATUSES = frozenset({"completed", "partial"})
WORKOUT_SOURCES = frozenset({"scheduled", "manual"})
WORKOUT_ORIENTATIONS = frozenset({"horizontal", "vertical", "mixed"})
CSV_COLUMNS = frozenset(
    {
        "user",
        "workout_id",
        "workout_date",
        "performed_date",
        "orientation",
        "workout_status",
        "source",
        "progression_eligible",
        "started_at",
        "completed_at",
        "workout_notes",
        "exercise",
        "set_number",
        "target_reps",
        "completed_reps",
        "weight",
        "unit",
        "rir",
        "technical_failure",
        "set_notes",
    }
)
WORKOUT_FIELDS = (
    "workout_date",
    "orientation",
    "workout_status",
    "source",
    "progression_eligible",
    "started_at",
    "completed_at",
    "workout_notes",
)


class HistoryImportConflict(GymError):
    """The source workout was already imported with different values."""


@dataclass(frozen=True)
class ExerciseClass:
    """Catalog fields an export does not carry but a new exercise requires."""

    category: Category
    orientation: Orientation
    equipment_type: str


@dataclass(frozen=True)
class HistorySet:
    set_number: int
    target_reps: int
    completed_reps: int
    weight: Decimal
    unit: str
    rir: int | None
    technical_failure: bool
    notes: str = ""


@dataclass(frozen=True)
class HistoryExercise:
    name: str
    classification: ExerciseClass
    performed_date: date
    sets: tuple[HistorySet, ...]


@dataclass(frozen=True)
class HistoryWorkout:
    source_workout_id: int
    local_date: date
    orientation: str
    status: str
    source: str
    progression_eligible: bool
    started_at: datetime
    completed_at: datetime | None
    notes: str
    exercises: tuple[HistoryExercise, ...]


def validate_source_label(source: str) -> None:
    if SOURCE_LABEL.fullmatch(source) is None:
        raise GymError("source label must be 1 to 64 lowercase letters, digits, '.', '_' or '-'")


def validate_history_workout(workout: HistoryWorkout, today: date) -> None:
    """Check one workout's intrinsic values before touching stored state."""
    label = f"workout {workout.source_workout_id}"
    if not 1 <= workout.source_workout_id <= MAX_SQLITE_INTEGER:
        raise GymError("source workout ID must be a positive integer")
    if workout.status not in WORKOUT_STATUSES:
        raise GymError(f"{label}: status must be completed or partial")
    if workout.source not in WORKOUT_SOURCES:
        raise GymError(f"{label}: source must be scheduled or manual")
    if workout.orientation not in WORKOUT_ORIENTATIONS:
        raise GymError(f"{label}: orientation must be horizontal, vertical or mixed")
    if workout.local_date > today:
        raise GymError(f"{label}: workout date is in the future")
    if workout.started_at.utcoffset() is None:
        raise GymError(f"{label}: started_at needs a UTC offset")
    if workout.completed_at is not None and (
        workout.completed_at.utcoffset() is None or workout.completed_at < workout.started_at
    ):
        raise GymError(f"{label}: completed_at needs a UTC offset and must follow started_at")
    if len(workout.notes) > MAX_NOTES:
        raise GymError(f"{label}: notes are too long")
    if not 1 <= len(workout.exercises) <= 20:
        raise GymError(f"{label}: a workout requires between 1 and 20 exercises")
    names = [exercise.name.casefold() for exercise in workout.exercises]
    if len(set(names)) != len(names):
        raise GymError(f"{label}: an exercise may appear only once")
    for exercise in workout.exercises:
        _validate_exercise(label, workout.local_date, exercise, today)


def _validate_exercise(
    label: str, local_date: date, exercise: HistoryExercise, today: date
) -> None:
    if not exercise.name or exercise.name != exercise.name.strip() or len(exercise.name) > MAX_NAME:
        raise GymError(f"{label}: exercise names must be 1 to {MAX_NAME} trimmed characters")
    label = f"{label}, {exercise.name}"
    if exercise.performed_date > today:
        raise GymError(f"{label}: performed date cannot be in the future")
    if not exercise.classification.equipment_type.strip():
        raise GymError(f"{label}: equipment type is required")
    if not 1 <= len(exercise.sets) <= 20:
        raise GymError(f"{label}: an exercise requires between 1 and 20 sets")
    if [entry.set_number for entry in exercise.sets] != list(range(1, len(exercise.sets) + 1)):
        raise GymError(f"{label}: set numbers must run from 1 without gaps")
    if len({entry.unit for entry in exercise.sets}) != 1 or exercise.sets[0].unit not in UNITS:
        raise GymError(f"{label}: every set must use one unit, lb or kg")
    for entry in exercise.sets:
        if entry.target_reps < 0 or entry.completed_reps < 0:
            raise GymError(f"{label}: reps must be non-negative")
        if not entry.weight.is_finite() or entry.weight < 0:
            raise GymError(f"{label}: loads must be finite and non-negative")
        if entry.rir is not None and not 0 <= entry.rir <= 3:
            raise GymError(f"{label}: RIR must be between 0 and 3")
        if len(entry.notes) > MAX_NOTES:
            raise GymError(f"{label}: set notes are too long")


def fingerprint(workout: HistoryWorkout) -> str:
    """Hash the canonical workout so equal loads such as 110 and 110.0 match."""

    def canonical(value: object) -> str:
        if isinstance(value, Decimal):
            return "0" if value.is_zero() else format(value.normalize(), "f")
        if isinstance(value, date):
            return value.isoformat()
        raise TypeError(type(value).__name__)

    encoded = json.dumps(asdict(workout), default=canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def import_history_workout(
    connection: sqlite3.Connection,
    owner_id: int,
    workout: HistoryWorkout,
    source: str,
    *,
    time_zone: ZoneInfo,
    now: datetime | None = None,
    request_id: UUID | None = None,
) -> dict[str, Any]:
    """Write one historical workout in the caller's transaction, or return the earlier write.

    Imported results keep their own dates, statuses, sets, RIR and notes. They
    feed later prescriptions the same way logged results do.
    """
    validate_source_label(source)
    today = (now or datetime.now(tz=time_zone)).astimezone(time_zone).date()
    validate_history_workout(workout, today)
    digest = fingerprint(workout)
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    owner = connection.execute(
        "SELECT id FROM users WHERE id=? AND active=1", (owner_id,)
    ).fetchone()
    if owner is None:
        raise WorkoutRecordNotFound("account not found")
    earlier = connection.execute(
        """SELECT workout_id,fingerprint FROM strength_history_imports
        WHERE owner_id=? AND source=? AND source_workout_id=?""",
        (owner_id, source, workout.source_workout_id),
    ).fetchone()
    if earlier is not None:
        if earlier["fingerprint"] != digest:
            raise HistoryImportConflict(
                f"workout {workout.source_workout_id} was already imported with different values"
            )
        return _payload(connection, workout, source, int(earlier["workout_id"]), [], True)

    request = str(request_id or uuid4())
    created: list[str] = []
    try:
        workout_id = insert_workout(connection, owner_id, workout)
        for sequence, exercise in enumerate(workout.exercises, start=1):
            exercise_id, new_name = _resolve_exercise(connection, owner_id, exercise)
            if new_name is not None:
                created.append(new_name)
            prescription_id = insert_exercise(
                connection, workout_id, exercise_id, sequence, exercise, time_zone
            )
            connection.execute(
                """INSERT INTO strength_audit_events(
                actor_id,operation,workout_id,prescription_id,outcome,request_id)
                VALUES(?,?,?,?,'imported',?)""",
                (owner_id, OPERATION, workout_id, prescription_id, request),
            )
        connection.execute(
            """INSERT INTO strength_history_imports(
            owner_id,source,source_workout_id,workout_id,fingerprint,progression_eligible)
            VALUES(?,?,?,?,?,?)""",
            (
                owner_id,
                source,
                workout.source_workout_id,
                workout_id,
                digest,
                int(workout.progression_eligible),
            ),
        )
    except sqlite3.IntegrityError as error:
        raise HistoryImportConflict(
            f"workout {workout.source_workout_id} conflicts with a stored workout"
        ) from error
    connection.execute("UPDATE sync_state SET pending=1 WHERE singleton=1")
    return _payload(connection, workout, source, workout_id, created, False)


def import_history(
    service: GymService,
    owner_id: int,
    workouts: tuple[HistoryWorkout, ...],
    source: str,
    *,
    time_zone: ZoneInfo,
    apply: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Import a whole file in one transaction. Without ``apply`` the transaction rolls back."""
    if not workouts:
        raise GymError("the history file contains no workouts")
    results: list[dict[str, Any]] = []
    connection = sqlite3.connect(service.database.path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        results = [
            import_history_workout(
                connection, owner_id, workout, source, time_zone=time_zone, now=now
            )
            for workout in workouts
        ]
        connection.execute("COMMIT" if apply else "ROLLBACK")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    created = sorted({name for result in results for name in result["created_exercises"]})
    return {
        "ok": True,
        "applied": apply,
        "source": source,
        "workouts": len(results),
        "already_imported": sum(result["duplicate"] for result in results),
        "exercises": sum(len(result["exercises"]) for result in results),
        "sets": sum(entry["sets"] for result in results for entry in result["exercises"]),
        "first_date": min(workout.local_date for workout in workouts).isoformat(),
        "last_date": max(workout.local_date for workout in workouts).isoformat(),
        "created_exercises": created,
        "imported": [
            {"source_workout_id": result["source_workout_id"], "workout_id": result["workout_id"]}
            for result in results
        ],
    }


def insert_workout(connection: sqlite3.Connection, owner_id: int, workout: HistoryWorkout) -> int:
    """Add a workout without its exercises, and return its ID."""
    cursor = connection.execute(
        """INSERT INTO workout_sessions(
        started_at,completed_at,local_date,source,orientation,status,notes,user_id)
        VALUES(?,?,?,?,?,?,?,?)""",
        (
            workout.started_at.astimezone(PACIFIC).isoformat(),
            workout.completed_at.astimezone(PACIFIC).isoformat() if workout.completed_at else None,
            workout.local_date.isoformat(),
            workout.source,
            workout.orientation,
            workout.status,
            workout.notes,
            owner_id,
        ),
    )
    return int(cursor.lastrowid or 0)


def _resolve_exercise(
    connection: sqlite3.Connection, owner_id: int, exercise: HistoryExercise
) -> tuple[int, str | None]:
    """Use the owner's or shared exercise of that name, or add it to the owner's catalog."""
    row = connection.execute(
        """SELECT e.id,e.category,e.orientation,e.default_unit FROM exercises e
        LEFT JOIN exercise_aliases a ON a.exercise_id=e.id AND a.alias=? COLLATE NOCASE
        AND (a.owner_id IS NULL OR a.owner_id=?)
        WHERE (e.owner_id=? OR e.owner_id IS NULL)
        AND (e.canonical_name=? COLLATE NOCASE OR a.id IS NOT NULL)
        ORDER BY e.canonical_name<>? COLLATE NOCASE,e.owner_id IS NULL,a.owner_id IS NULL,e.id
        LIMIT 1""",
        (exercise.name, owner_id, owner_id, exercise.name, exercise.name),
    ).fetchone()
    expected = exercise.classification
    if row is not None:
        if (row["category"], row["orientation"]) != (expected.category, expected.orientation):
            raise GymError(
                f"{exercise.name} is already a {row['orientation']} {row['category']} exercise"
            )
        if row["default_unit"] != exercise.sets[0].unit:
            raise GymError(f"{exercise.name} is recorded in {row['default_unit']}")
        return int(row["id"]), None
    return add_exercise(connection, owner_id, exercise.name, expected, exercise.sets[0].unit)


def add_exercise(
    connection: sqlite3.Connection,
    owner_id: int,
    name: str,
    classification: ExerciseClass,
    unit: str,
) -> tuple[int, str]:
    """Add an exercise to the owner's catalog, and return its ID and stored name."""
    name = name.title() if name == name.lower() else name
    cursor = connection.execute(
        """INSERT INTO exercises(
        canonical_name,category,orientation,equipment_type,default_unit,owner_id)
        VALUES(?,?,?,?,?,?)""",
        (
            name,
            classification.category.value,
            classification.orientation.value,
            classification.equipment_type.strip(),
            unit,
            owner_id,
        ),
    )
    return int(cursor.lastrowid or 0), name


def insert_exercise(
    connection: sqlite3.Connection,
    workout_id: int,
    exercise_id: int,
    sequence: int,
    exercise: HistoryExercise,
    time_zone: ZoneInfo,
) -> int:
    """Add one performed exercise and its sets to a workout, and return its prescription ID."""
    cursor = connection.execute(
        """INSERT INTO workout_exercises(
        workout_session_id,exercise_id,unit,sequence,status,performed_local_date,
        performed_time_zone,performed_date_explicit,result_revision)
        VALUES(?,?,?,?,'completed',?,?,1,1)""",
        (
            workout_id,
            exercise_id,
            exercise.sets[0].unit,
            sequence,
            exercise.performed_date.isoformat(),
            time_zone.key,
        ),
    )
    prescription_id = int(cursor.lastrowid or 0)
    connection.executemany(
        """INSERT INTO sets(
        workout_exercise_id,set_number,target_reps,completed_reps,weight,unit,rir,
        technical_failure,notes) VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            (
                prescription_id,
                entry.set_number,
                entry.target_reps,
                entry.completed_reps,
                float(entry.weight),
                entry.unit,
                entry.rir,
                int(entry.technical_failure),
                entry.notes,
            )
            for entry in exercise.sets
        ),
    )
    return prescription_id


def _payload(
    connection: sqlite3.Connection,
    workout: HistoryWorkout,
    source: str,
    workout_id: int,
    created: list[str],
    duplicate: bool,
) -> dict[str, Any]:
    rows = connection.execute(
        """SELECT wx.id AS prescription_id,e.canonical_name AS exercise,
        wx.performed_local_date,COUNT(s.id) AS sets FROM workout_exercises wx
        JOIN exercises e ON e.id=wx.exercise_id
        LEFT JOIN sets s ON s.workout_exercise_id=wx.id
        WHERE wx.workout_session_id=? GROUP BY wx.id ORDER BY wx.sequence""",
        (workout_id,),
    ).fetchall()
    return {
        "ok": True,
        "duplicate": duplicate,
        "source": source,
        "source_workout_id": workout.source_workout_id,
        "workout_id": workout_id,
        "status": workout.status,
        "local_date": workout.local_date.isoformat(),
        "exercises": [dict(row) for row in rows],
        "created_exercises": created,
    }


def parse_catalog(text: str) -> dict[str, ExerciseClass]:
    """Read ``{"Exercise name": {"category", "orientation", "equipment_type"}}``."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as error:
        raise GymError("the exercise catalog is not valid JSON") from error
    if not isinstance(raw, dict) or not raw:
        raise GymError("the exercise catalog must map exercise names to their classification")
    catalog: dict[str, ExerciseClass] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict) or spec.keys() != {
            "category",
            "orientation",
            "equipment_type",
        }:
            raise GymError(f"{name}: give exactly category, orientation and equipment_type")
        try:
            classification = ExerciseClass(
                Category(spec["category"]),
                Orientation(spec["orientation"]),
                str(spec["equipment_type"]),
            )
        except ValueError as error:
            raise GymError(f"{name}: {error}") from error
        if name.casefold() in catalog:
            raise GymError(f"{name} appears twice in the exercise catalog")
        catalog[name.casefold()] = classification
    return catalog


def parse_history_csv(
    text: str, catalog: Mapping[str, ExerciseClass]
) -> tuple[HistoryWorkout, ...]:
    """Group one account's set rows into workouts, oldest first."""
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames is None or set(reader.fieldnames) != CSV_COLUMNS:
        raise GymError("the history file does not have the expected columns")
    rows: list[tuple[int, dict[str, str]]] = []
    for line, row in enumerate(reader, start=2):
        if len(rows) >= MAX_CSV_ROWS:
            raise GymError(f"the history file has more than {MAX_CSV_ROWS} rows")
        if None in row or any(value is None for value in row.values()):
            raise GymError(f"line {line}: the row does not match the header")
        rows.append((line, row))
    if not rows:
        raise GymError("the history file contains no workouts")
    if len({row["user"] for _, row in rows}) != 1:
        raise GymError("the history file must hold one person's workouts")
    missing = sorted(
        {row["exercise"] for _, row in rows if row["exercise"].casefold() not in catalog}
    )
    if missing:
        raise GymError(f"the exercise catalog has no entry for: {', '.join(missing)}")

    grouped: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for line, row in rows:
        grouped.setdefault(row["workout_id"], []).append((line, row))
    workouts = [_parse_workout(group, catalog) for group in grouped.values()]
    return tuple(sorted(workouts, key=lambda item: (item.started_at, item.source_workout_id)))


def _parse_workout(
    group: list[tuple[int, dict[str, str]]], catalog: Mapping[str, ExerciseClass]
) -> HistoryWorkout:
    first_line, first = group[0]
    for line, row in group:
        changed = [field for field in WORKOUT_FIELDS if row[field] != first[field]]
        if changed:
            raise GymError(f"line {line}: {changed[0]} differs within workout {row['workout_id']}")
    exercises: dict[str, list[tuple[int, dict[str, str]]]] = {}
    for line, row in group:
        exercises.setdefault(row["exercise"], []).append((line, row))
    try:
        return HistoryWorkout(
            source_workout_id=_integer(first["workout_id"]),
            local_date=_date(first["workout_date"]),
            orientation=first["orientation"],
            status=first["workout_status"],
            source=first["source"],
            progression_eligible=_boolean(first["progression_eligible"]),
            started_at=datetime.fromisoformat(first["started_at"]),
            completed_at=(
                datetime.fromisoformat(first["completed_at"]) if first["completed_at"] else None
            ),
            notes=first["workout_notes"],
            exercises=tuple(
                _parse_exercise(name, entries, catalog) for name, entries in exercises.items()
            ),
        )
    except ValueError as error:
        raise GymError(f"line {first_line}: {error}") from error


def _parse_exercise(
    name: str, entries: list[tuple[int, dict[str, str]]], catalog: Mapping[str, ExerciseClass]
) -> HistoryExercise:
    dates = {row["performed_date"] for _, row in entries}
    if len(dates) != 1:
        raise GymError(f"line {entries[0][0]}: {name} has more than one performed date")
    sets = []
    for line, row in entries:
        try:
            sets.append(
                HistorySet(
                    set_number=_integer(row["set_number"]),
                    target_reps=_integer(row["target_reps"]),
                    completed_reps=_integer(row["completed_reps"]),
                    weight=_decimal(row["weight"]),
                    unit=row["unit"],
                    rir=_integer(row["rir"]) if row["rir"] else None,
                    technical_failure=_boolean(row["technical_failure"]),
                    notes=row["set_notes"],
                )
            )
        except ValueError as error:
            raise GymError(f"line {line}: {error}") from error
    return HistoryExercise(
        name=name,
        classification=catalog[name.casefold()],
        performed_date=_date(dates.pop()),
        sets=tuple(sorted(sets, key=lambda entry: entry.set_number)),
    )


def _integer(value: str) -> int:
    if not value.isascii() or not value.lstrip("-").isdecimal() or len(value) > 19:
        raise ValueError(f"{value!r} is not a whole number")
    return int(value)


def _decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{value!r} is not a number") from error


def _date(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError(f"{value!r} is not a YYYY-MM-DD date")
    return parsed


def _boolean(value: str) -> bool:
    if value not in {"true", "false"}:
        raise ValueError(f"{value!r} is not true or false")
    return value == "true"
