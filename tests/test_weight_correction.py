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
from gym_tracker.service import (
    GymError,
    GymService,
    StrengthWeightCorrection,
    WorkoutRecordNotFound,
    WorkoutStateConflict,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 3, 20, 12, tzinfo=PACIFIC)
SQUAT = ExerciseClass(Category.LEGS, Orientation.VERTICAL, "barbell")
DAY = date(2026, 3, 2)


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    return GymService(Database(tmp_path / "iron.sqlite3"))


def _load_squats(service: GymService) -> tuple[int, dict[str, int]]:
    """Load one 3-set squat result at 80 lb and return its owner and identifiers."""
    owner_id = service._user_id("geoff")
    squat = HistoryExercise(
        "Fixture Squat",
        SQUAT,
        DAY,
        tuple(
            HistorySet(number, 5, reps, Decimal(80), "lb", 1, False, "")
            for number, reps in ((1, 5), (2, 5), (3, 7))
        ),
    )
    workout = HistoryWorkout(
        1,
        DAY,
        "vertical",
        "completed",
        "scheduled",
        True,
        datetime(2026, 3, 2, 8, tzinfo=PACIFIC),
        datetime(2026, 3, 2, 9, tzinfo=PACIFIC),
        "",
        (squat,),
    )
    import_history(service, owner_id, (workout,), "fixture", time_zone=PACIFIC, apply=True, now=NOW)
    (stored,) = service.performed_history(owner_id, from_date=DAY, through_date=DAY)
    first = stored["sets"][0]
    return owner_id, {
        "workout_id": int(stored["workout_id"]),
        "prescription_id": int(first["prescription_id"]),
        "revision": int(first["result_revision"]),
    }


def _correction(ids: dict[str, int], *weights: tuple[int, str]) -> StrengthWeightCorrection:
    return StrengthWeightCorrection(
        ids["workout_id"],
        ids["prescription_id"],
        ids["revision"],
        tuple((number, Decimal(weight)) for number, weight in weights),
    )


def _sets(service: GymService, owner_id: int) -> list[tuple[int, int, float, str]]:
    (stored,) = service.performed_history(owner_id, from_date=DAY, through_date=DAY)
    return [
        (entry["set_number"], entry["completed_reps"], entry["weight"], entry["unit"])
        for entry in stored["sets"]
    ]


def test_correction_changes_only_the_named_weights(service: GymService) -> None:
    owner_id, ids = _load_squats(service)
    with service.database.connect() as connection:
        connection.execute("UPDATE sync_state SET pending=0")
    result = service.correct_performed_set_weights(owner_id, _correction(ids, (1, "85"), (3, "85")))
    assert result == {
        "ok": True,
        "workout_id": ids["workout_id"],
        "prescription_id": ids["prescription_id"],
        "result_revision": ids["revision"] + 1,
        "sets": [
            {"set_number": 1, "weight": 85.0, "unit": "lb"},
            {"set_number": 2, "weight": 80.0, "unit": "lb"},
            {"set_number": 3, "weight": 85.0, "unit": "lb"},
        ],
    }
    assert _sets(service, owner_id) == [(1, 5, 85.0, "lb"), (2, 5, 80.0, "lb"), (3, 7, 85.0, "lb")]
    with service.database.connect() as connection:
        assert connection.execute("SELECT pending FROM sync_state").fetchone()[0] == 1


def test_stale_revision_is_refused_and_changes_nothing(service: GymService) -> None:
    owner_id, ids = _load_squats(service)
    service.correct_performed_set_weights(owner_id, _correction(ids, (1, "85")))
    with pytest.raises(WorkoutStateConflict):
        service.correct_performed_set_weights(owner_id, _correction(ids, (2, "85")))
    assert [entry[2] for entry in _sets(service, owner_id)] == [85.0, 80.0, 80.0]


def test_other_owner_and_unknown_result_are_not_found(service: GymService) -> None:
    owner_id, ids = _load_squats(service)
    other = service._user_id("freedom")
    with pytest.raises(WorkoutRecordNotFound):
        service.correct_performed_set_weights(other, _correction(ids, (1, "85")))
    missing = ids | {"prescription_id": ids["prescription_id"] + 99}
    with pytest.raises(WorkoutRecordNotFound):
        service.correct_performed_set_weights(owner_id, _correction(missing, (1, "85")))
    assert [entry[2] for entry in _sets(service, owner_id)] == [80.0, 80.0, 80.0]


@pytest.mark.parametrize(
    ("weights", "message"),
    [
        ((), "each set once"),
        (((1, "85"), (1, "90")), "each set once"),
        (((1, "-5"),), "zero or more"),
        (((1, "NaN"),), "zero or more"),
        (((4, "85"),), "no recorded set 4"),
    ],
)
def test_bad_corrections_are_refused(
    service: GymService, weights: tuple[tuple[int, str], ...], message: str
) -> None:
    owner_id, ids = _load_squats(service)
    with pytest.raises(GymError, match=message):
        service.correct_performed_set_weights(owner_id, _correction(ids, *weights))
    assert [entry[2] for entry in _sets(service, owner_id)] == [80.0, 80.0, 80.0]


def test_weight_must_be_on_the_required_equipment(service: GymService) -> None:
    owner_id, ids = _load_squats(service)
    service.set_exercise_equipment(
        "Fixture bar",
        "barbell",
        tuple(Decimal(load) for load in ("45", "65", "85", "95")),
        ("Fixture Squat",),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    with pytest.raises(GymError, match="not supported by the required equipment"):
        service.correct_performed_set_weights(owner_id, _correction(ids, (1, "90")))
    corrected = service.correct_performed_set_weights(
        owner_id, _correction(ids, (1, "85"), (2, "85"), (3, "85"))
    )
    assert [entry["weight"] for entry in corrected["sets"]] == [85.0, 85.0, 85.0]
