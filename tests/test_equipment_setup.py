from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.history_import import (
    ExerciseClass,
    HistoryExercise,
    HistorySet,
    HistoryWorkout,
    import_history,
)
from gym_tracker.service import GymError, GymService

PACIFIC = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 3, 20, 12, tzinfo=PACIFIC)
PRESS = ExerciseClass(Category.PUSH, Orientation.HORIZONTAL, "machine")
SQUAT = ExerciseClass(Category.LEGS, Orientation.VERTICAL, "bodyweight")
LOADS = tuple(Decimal(load) for load in ("55", "70", "80", "95", "110"))


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    return GymService(Database(tmp_path / "iron.sqlite3"))


def _workout(source_id: int, day: date, exercise: HistoryExercise) -> HistoryWorkout:
    orientation = exercise.classification.orientation.value
    return HistoryWorkout(
        source_id,
        day,
        orientation,
        "completed",
        "scheduled",
        True,
        datetime(day.year, day.month, day.day, 8, tzinfo=PACIFIC),
        datetime(day.year, day.month, day.day, 9, tzinfo=PACIFIC),
        "",
        (exercise,),
    )


def _load_press(service: GymService, weight: str = "80") -> int:
    """Load a 3x5 press at one weight, then a squat day so a press day comes next."""
    owner_id = service._user_id("geoff")
    press_day, squat_day = date(2026, 3, 2), date(2026, 3, 4)
    press = HistoryExercise(
        "Fixture Press",
        PRESS,
        press_day,
        tuple(
            HistorySet(number, 5, 5, Decimal(weight), "lb", 1, False, "") for number in (1, 2, 3)
        ),
    )
    squat = HistoryExercise(
        "Fixture Squat",
        SQUAT,
        squat_day,
        (HistorySet(1, 15, 15, Decimal(0), "lb", 3, False, ""),),
    )
    import_history(
        service,
        owner_id,
        (_workout(1, press_day, press), _workout(2, squat_day, squat)),
        "fixture",
        time_zone=PACIFIC,
        apply=True,
        now=NOW,
    )
    return owner_id


def _press_weight(service: GymService, owner_id: int) -> float:
    begun = service.begin_workout(scheduled=True, owner_id=owner_id, now=NOW)
    (press,) = [row for row in begun["recommendations"] if row["exercise"] == "Fixture Press"]
    return float(press["weight"])


@pytest.mark.parametrize(("direction", "expected"), [("increase", 95.0), ("decrease", 70.0)])
def test_next_weight_steps_through_the_listed_loads(
    service: GymService, direction: str, expected: float
) -> None:
    owner_id = _load_press(service)
    result = service.set_exercise_equipment(
        "Fixture stack",
        "machine",
        LOADS,
        ("fixture press",),
        unit="lb",
        progression_direction=direction,
        owner_id=owner_id,
    )
    assert result == {
        "ok": True,
        "equipment": "Fixture stack",
        "unit": "lb",
        "loads": [55.0, 70.0, 80.0, 95.0, 110.0],
        "progression_direction": direction,
        "exercises": [
            {"exercise": "Fixture Press", "last_weight": 80.0, "last_weight_on_equipment": True}
        ],
    }
    assert _press_weight(service, owner_id) == expected


def test_rerun_replaces_the_exercise_equipment(service: GymService) -> None:
    owner_id = _load_press(service, "85")
    first = service.set_exercise_equipment(
        "First stack",
        "machine",
        LOADS,
        ("Fixture Press",),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    assert first["exercises"][0]["last_weight_on_equipment"] is False
    again = service.set_exercise_equipment(
        "Second stack",
        "machine",
        (Decimal(85), Decimal(90)),
        ("Fixture Press",),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    assert again["exercises"][0]["last_weight_on_equipment"] is True
    with service.database.connect() as connection:
        linked = connection.execute(
            """SELECT q.name,q.increment FROM exercise_equipment ee
            JOIN equipment q ON q.id=ee.equipment_id"""
        ).fetchall()
    assert [(row["name"], row["increment"]) for row in linked] == [("Second stack", 5.0)]
    assert _press_weight(service, owner_id) == 90.0


def test_exercise_without_results_and_single_load(service: GymService) -> None:
    owner_id = service._user_id("geoff")
    service.add_exercise(
        "Fixture Curl", Category.PULL, Orientation.VERTICAL, "dumbbell", owner_id=owner_id
    )
    result = service.set_exercise_equipment(
        "Fixture dumbbell",
        "dumbbell",
        (Decimal(20), Decimal(20)),
        ("Fixture Curl",),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    assert result["loads"] == [20.0]
    assert result["exercises"] == [
        {"exercise": "Fixture Curl", "last_weight": None, "last_weight_on_equipment": None}
    ]


@pytest.mark.parametrize(
    ("loads", "exercises", "unit", "direction", "message"),
    [
        ((), ("Fixture Press",), "lb", "increase", "at least one load"),
        ((Decimal(-5),), ("Fixture Press",), "lb", "increase", "at least one load"),
        ((Decimal("NaN"),), ("Fixture Press",), "lb", "increase", "at least one load"),
        (LOADS, ("Fixture Press",), "stone", "increase", "lb or kg"),
        (LOADS, ("Fixture Press",), "lb", "sideways", "increase or decrease"),
        (LOADS, (), "lb", "increase", "each exercise once"),
        (LOADS, ("Fixture Press", "fixture press"), "lb", "increase", "each exercise once"),
        (LOADS, ("Fixture Press",), "kg", "increase", "recorded in lb"),
        (LOADS, ("Fixture Press", "Nobody Lift"), "lb", "increase", "unknown exercise"),
    ],
)
def test_bad_setup_is_refused_and_writes_nothing(
    service: GymService,
    loads: tuple[Decimal, ...],
    exercises: tuple[str, ...],
    unit: str,
    direction: str,
    message: str,
) -> None:
    owner_id = _load_press(service)
    with pytest.raises(GymError, match=message):
        service.set_exercise_equipment(
            "Fixture stack",
            "machine",
            loads,
            exercises,
            unit=unit,
            progression_direction=direction,
            owner_id=owner_id,
        )
    with service.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM equipment").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM exercise_equipment").fetchone()[0] == 0


def test_shared_and_other_owner_exercises_are_refused(service: GymService) -> None:
    owner_id = _load_press(service)
    service.add_exercise("Shared Fixture Lift", Category.LEGS, Orientation.VERTICAL, "machine")
    other = service._user_id("freedom")
    for exercise, who in (("Shared Fixture Lift", owner_id), ("Fixture Press", other)):
        with pytest.raises(GymError, match="unknown exercise"):
            service.set_exercise_equipment(
                "Fixture stack",
                "machine",
                LOADS,
                (exercise,),
                unit="lb",
                progression_direction="increase",
                owner_id=who,
            )
