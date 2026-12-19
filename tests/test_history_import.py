"""History import: exported workouts land once, keep their facts and drive the next workout."""

import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from gym_tracker.cli import app
from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.history_import import (
    ExerciseClass,
    HistoryExercise,
    HistoryImportConflict,
    HistorySet,
    HistoryWorkout,
    fingerprint,
    import_history,
    import_history_workout,
    parse_catalog,
    parse_history_csv,
    validate_history_workout,
    validate_source_label,
)
from gym_tracker.service import GymError, GymService, WorkoutRecordNotFound
from gym_tracker.support_closure import IronSupportClosure
from gym_tracker.support_export import export_iron_account

PACIFIC = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 3, 20, 12, tzinfo=PACIFIC)
PRESS = ExerciseClass(Category.PUSH, Orientation.HORIZONTAL, "machine")
ROW = ExerciseClass(Category.PULL, Orientation.HORIZONTAL, "cable")
SQUAT = ExerciseClass(Category.LEGS, Orientation.VERTICAL, "bodyweight")

CATALOG = json.dumps(
    {
        "Fixture Press": {
            "category": "push",
            "orientation": "horizontal",
            "equipment_type": "machine",
        },
        "Fixture Row": {"category": "pull", "orientation": "horizontal", "equipment_type": "cable"},
    }
)
HEADER = (
    "user,workout_id,workout_date,performed_date,orientation,workout_status,source,"
    "progression_eligible,started_at,completed_at,workout_notes,exercise,set_number,"
    "target_reps,completed_reps,weight,unit,rir,technical_failure,set_notes"
)
CSV_ROWS = [
    "fixture,7,2026-03-02,2026-03-02,horizontal,completed,scheduled,true,"
    "2026-03-02T08:00:00-08:00,2026-03-02T08:50:00-08:00,,Fixture Press,1,10,10,80,lb,,false,",
    "fixture,7,2026-03-02,2026-03-02,horizontal,completed,scheduled,true,"
    "2026-03-02T08:00:00-08:00,2026-03-02T08:50:00-08:00,,Fixture Press,2,10,9,80,lb,1,true,grip",
    "fixture,3,2026-02-23,2026-03-01,horizontal,partial,manual,false,"
    "2026-02-23T08:00:00-08:00,,Short day,Fixture Row,1,12,12,40.5,lb,2,false,",
]


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    return GymService(Database(tmp_path / "iron.sqlite3"))


def history_set(number: int, reps: int, weight: str, rir: int | None = 1) -> HistorySet:
    return HistorySet(number, 10, reps, Decimal(weight), "lb", rir, False, "")


def workout(
    source_id: int = 1,
    *,
    day: date = date(2026, 3, 2),
    status: str = "completed",
    exercises: tuple[HistoryExercise, ...] | None = None,
    notes: str = "",
) -> HistoryWorkout:
    started = datetime(day.year, day.month, day.day, 8, tzinfo=PACIFIC)
    return HistoryWorkout(
        source_workout_id=source_id,
        local_date=day,
        orientation="horizontal",
        status=status,
        source="scheduled",
        progression_eligible=True,
        started_at=started,
        completed_at=None if status == "partial" else started.replace(hour=9),
        notes=notes,
        exercises=exercises
        or (
            HistoryExercise(
                "Fixture Press",
                PRESS,
                day,
                (history_set(1, 10, "80", None), history_set(2, 9, "80", 1)),
            ),
            HistoryExercise("Fixture Row", ROW, day, (history_set(1, 12, "40.5", 2),)),
        ),
    )


def owner(service: GymService) -> int:
    return service._user_id("geoff")


def test_import_keeps_every_fact_and_is_idempotent(service: GymService) -> None:
    owner_id = owner(service)
    first = workout(notes="Felt strong")
    with service.database.connect() as connection:
        result = import_history_workout(
            connection, owner_id, first, "fixture", time_zone=PACIFIC, now=NOW
        )
    assert result["duplicate"] is False
    assert result["status"] == "completed"
    assert sorted(result["created_exercises"]) == ["Fixture Press", "Fixture Row"]
    with service.database.connect() as connection:
        again = import_history_workout(
            connection, owner_id, first, "fixture", time_zone=PACIFIC, now=NOW
        )
        assert again["duplicate"] is True
        assert again["workout_id"] == result["workout_id"]
        assert connection.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0] == 1
        row = connection.execute(
            "SELECT local_date, status, notes, started_at, completed_at FROM workout_sessions"
        ).fetchone()
        assert tuple(row)[:3] == ("2026-03-02", "completed", "Felt strong")
        sets = connection.execute(
            "SELECT completed_reps, weight, rir, technical_failure FROM sets ORDER BY id"
        ).fetchall()
    assert [tuple(item) for item in sets] == [(10, 80, None, 0), (9, 80, 1, 0), (12, 40.5, 2, 0)]
    (history,) = service.performed_history(owner_id)
    assert history["local_date"] == "2026-03-02"


def test_changed_rerun_is_refused_and_writes_nothing(service: GymService) -> None:
    owner_id = owner(service)
    with service.database.connect() as connection:
        import_history_workout(
            connection, owner_id, workout(), "fixture", time_zone=PACIFIC, now=NOW
        )
    changed = workout(notes="edited")
    with service.database.connect() as connection, pytest.raises(HistoryImportConflict):
        import_history_workout(connection, owner_id, changed, "fixture", time_zone=PACIFIC, now=NOW)
    with service.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0] == 1
        # Another source label is a separate import.
        other = import_history_workout(
            connection,
            owner_id,
            workout(day=date(2026, 3, 9)),
            "other-source",
            time_zone=PACIFIC,
            now=NOW,
        )
    assert other["duplicate"] is False


def test_dry_run_rolls_back_and_apply_commits(service: GymService) -> None:
    owner_id = owner(service)
    partial = workout(2, day=date(2026, 2, 23), status="partial")
    dry = import_history(
        service, owner_id, [partial, workout()], "fixture", time_zone=PACIFIC, apply=False, now=NOW
    )
    assert dry["applied"] is False
    assert dry["workouts"] == 2
    assert dry["sets"] == 6
    assert service.performed_history(owner_id) == []
    applied = import_history(
        service, owner_id, [partial, workout()], "fixture", time_zone=PACIFIC, apply=True, now=NOW
    )
    assert applied["applied"] is True
    assert applied["already_imported"] == 0
    rerun = import_history(
        service, owner_id, [partial, workout()], "fixture", time_zone=PACIFIC, apply=True, now=NOW
    )
    assert rerun["already_imported"] == 2
    statuses = {item["local_date"]: item["status"] for item in service.performed_history(owner_id)}
    assert statuses == {"2026-03-02": "completed", "2026-02-23": "partial"}


def test_imported_history_drives_next_workout(service: GymService) -> None:
    owner_id = owner(service)
    squat_day = date(2026, 3, 4)
    legs = HistoryExercise("Fixture Squat", SQUAT, squat_day, (history_set(1, 15, "0", 3),))
    vertical = HistoryWorkout(
        2,
        squat_day,
        "vertical",
        "completed",
        "scheduled",
        True,
        datetime(2026, 3, 4, 8, tzinfo=PACIFIC),
        datetime(2026, 3, 4, 9, tzinfo=PACIFIC),
        "",
        (legs,),
    )
    import_history(
        service, owner_id, [workout(), vertical], "fixture", time_zone=PACIFIC, apply=True, now=NOW
    )
    begun = service.begin_workout(scheduled=True, owner_id=owner_id, now=NOW)
    assert begun["orientation"] == "horizontal"


def test_existing_exercise_is_reused_or_refused(service: GymService) -> None:
    owner_id = owner(service)
    with service.database.connect() as connection:
        import_history_workout(connection, owner_id, workout(), "a", time_zone=PACIFIC, now=NOW)
    reused = workout(2, day=date(2026, 3, 3))
    with service.database.connect() as connection:
        result = import_history_workout(
            connection, owner_id, reused, "a", time_zone=PACIFIC, now=NOW
        )
    assert result["created_exercises"] == []
    wrong = workout(
        3,
        day=date(2026, 3, 5),
        exercises=(
            HistoryExercise(
                "fixture press",
                ExerciseClass(Category.PULL, Orientation.VERTICAL, "machine"),
                date(2026, 3, 5),
                (history_set(1, 10, "80"),),
            ),
        ),
    )
    with service.database.connect() as connection, pytest.raises(GymError):
        import_history_workout(connection, owner_id, wrong, "a", time_zone=PACIFIC, now=NOW)


def test_unknown_owner_is_refused(service: GymService) -> None:
    with service.database.connect() as connection, pytest.raises(WorkoutRecordNotFound):
        import_history_workout(connection, 9999, workout(), "a", time_zone=PACIFIC, now=NOW)


@pytest.mark.parametrize(
    "bad",
    [
        workout(day=date(2026, 4, 1)),
        workout(status="skipped"),
        workout(notes="x" * 2001),
        workout(
            exercises=(
                HistoryExercise(
                    "Fixture Press", PRESS, date(2026, 3, 2), (history_set(2, 9, "80"),)
                ),
            )
        ),
        workout(
            exercises=(
                HistoryExercise(
                    "Fixture Press", PRESS, date(2026, 3, 2), (history_set(1, 9, "80", rir=4),)
                ),
            )
        ),
        workout(
            exercises=(
                HistoryExercise(
                    "Fixture Press", PRESS, date(2026, 4, 1), (history_set(1, 9, "80"),)
                ),
            )
        ),
        workout(
            exercises=(
                HistoryExercise(
                    "Fixture Press", PRESS, date(2026, 3, 2), (history_set(1, 9, "-1"),)
                ),
            )
        ),
        workout(
            exercises=(
                HistoryExercise("A", PRESS, date(2026, 3, 2), (history_set(1, 9, "1"),)),
                HistoryExercise("a", PRESS, date(2026, 3, 2), (history_set(1, 9, "1"),)),
            )
        ),
    ],
)
def test_invalid_workouts_are_refused(bad: HistoryWorkout) -> None:
    with pytest.raises(GymError):
        validate_history_workout(bad, NOW.date())


def test_source_label_and_fingerprint() -> None:
    validate_source_label("old-tracker.v1")
    for bad in ("", "Upper", "-lead", "x" * 65):
        with pytest.raises(GymError):
            validate_source_label(bad)
    assert fingerprint(workout()) == fingerprint(workout())
    assert fingerprint(workout()) != fingerprint(workout(notes="other"))


def test_parse_csv_groups_rows_and_keeps_partials() -> None:
    parsed = parse_history_csv("\n".join([HEADER, *CSV_ROWS]), parse_catalog(CATALOG))
    assert [item.source_workout_id for item in parsed] == [3, 7]
    partial, done = parsed
    assert partial.status == "partial"
    assert partial.completed_at is None
    assert partial.exercises[0].performed_date == date(2026, 3, 1)
    assert partial.progression_eligible is False
    press = done.exercises[0]
    assert [entry.rir for entry in press.sets] == [None, 1]
    assert press.sets[1].technical_failure is True
    assert press.sets[1].notes == "grip"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("user,workout_id\nfixture,1", "columns"),
        (HEADER + "\n" + CSV_ROWS[0].replace("Fixture Press", "Mystery Lift"), "Mystery Lift"),
        (
            HEADER + "\n" + CSV_ROWS[0] + "\n" + CSV_ROWS[1].replace("fixture,7", "other,7"),
            "one person",
        ),
        (HEADER + "\n" + CSV_ROWS[0].replace(",80,lb", ",heavy,lb"), "line 2"),
        (HEADER + "\n" + CSV_ROWS[0] + "\n" + CSV_ROWS[1].replace("scheduled", "manual"), "line 3"),
        (HEADER + "\n" + CSV_ROWS[0].replace(",false,", ",maybe,"), "line 2"),
    ],
)
def test_parse_csv_reports_problems(text: str, message: str) -> None:
    with pytest.raises(GymError, match=message):
        parse_history_csv(text, parse_catalog(CATALOG))


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        "not json",
        json.dumps({"X": {"category": "push", "orientation": "horizontal"}}),
        json.dumps({"X": {"category": "arms", "orientation": "horizontal", "equipment_type": "m"}}),
        json.dumps(
            {
                "X": {"category": "push", "orientation": "horizontal", "equipment_type": "m"},
                "x": {"category": "push", "orientation": "horizontal", "equipment_type": "m"},
            }
        ),
    ],
)
def test_parse_catalog_refuses_bad_entries(text: str) -> None:
    with pytest.raises(GymError):
        parse_catalog(text)


def test_closure_and_export_include_import_ledger(service: GymService) -> None:
    owner_id = owner(service)
    import_history(
        service, owner_id, [workout()], "fixture", time_zone=PACIFIC, apply=True, now=NOW
    )
    exported = export_iron_account(service.database, owner_id)
    assert exported["records"]["history_imports"][0]["source"] == "fixture"
    with service.database.connect() as connection:
        counts = dict(IronSupportClosure._counts(connection, owner_id))
        assert counts["history_imports"] == 1
        connection.execute("BEGIN IMMEDIATE")
        IronSupportClosure._purge(connection, owner_id, "retired-fixture")
        connection.execute("COMMIT")
        assert (
            connection.execute("SELECT COUNT(*) FROM strength_history_imports").fetchone()[0] == 0
        )


def test_cli_dry_run_then_apply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GYM_DATABASE_PATH", str(tmp_path / "gym.sqlite3"))
    history = tmp_path / "history.csv"
    history.write_text("\n".join([HEADER, *CSV_ROWS]) + "\n")
    catalog = tmp_path / "catalog.json"
    catalog.write_text(CATALOG)
    base = [
        "history",
        "import",
        str(history),
        "--catalog",
        str(catalog),
        "--user",
        "geoff",
        "--source",
        "fixture",
    ]
    dry = CliRunner().invoke(app, base)
    assert dry.exit_code == 0, dry.stdout
    assert json.loads(dry.stdout)["applied"] is False
    applied = CliRunner().invoke(app, [*base, "--apply"])
    assert json.loads(applied.stdout)["workouts"] == 2
    again = CliRunner().invoke(app, [*base, "--apply"])
    assert json.loads(again.stdout)["already_imported"] == 2
    bad_zone = CliRunner().invoke(app, [*base, "--time-zone", "Mars/Base"])
    assert bad_zone.exit_code == 1


def test_corrected_earlier_performed_date_is_accepted() -> None:
    earlier = HistoryExercise("Fixture Press", PRESS, date(2026, 3, 1), (history_set(1, 9, "80"),))
    validate_history_workout(workout(exercises=(earlier,)), NOW.date())


def test_unit_mismatch_with_existing_exercise_is_refused(service: GymService) -> None:
    owner_id = owner(service)
    with service.database.connect() as connection:
        import_history_workout(connection, owner_id, workout(), "a", time_zone=PACIFIC, now=NOW)
    kilos = HistorySet(1, 10, 10, Decimal("40"), "kg", 1, False, "")
    other = workout(
        2,
        day=date(2026, 3, 3),
        exercises=(HistoryExercise("Fixture Press", PRESS, date(2026, 3, 3), (kilos,)),),
    )
    with service.database.connect() as connection, pytest.raises(GymError, match="lb"):
        import_history_workout(connection, owner_id, other, "a", time_zone=PACIFIC, now=NOW)


def test_offsets_are_stored_in_service_time_so_order_is_chronological(service: GymService) -> None:
    owner_id = owner(service)
    utc = ZoneInfo("UTC")
    horizontal = replace(
        workout(1, day=date(2026, 3, 2)),
        started_at=datetime(2026, 3, 2, 18, tzinfo=utc),
        completed_at=datetime(2026, 3, 2, 18, 30, tzinfo=utc),
    )
    legs = HistoryExercise("Fixture Squat", SQUAT, date(2026, 3, 2), (history_set(1, 15, "0", 3),))
    vertical = replace(
        workout(2, day=date(2026, 3, 2), exercises=(legs,)),
        orientation="vertical",
        source="manual",
        started_at=datetime(2026, 3, 2, 11, tzinfo=PACIFIC),
        completed_at=datetime(2026, 3, 2, 11, 30, tzinfo=PACIFIC),
    )
    import_history(
        service, owner_id, [horizontal, vertical], "a", time_zone=PACIFIC, apply=True, now=NOW
    )
    with service.database.connect() as connection:
        stored = connection.execute(
            "SELECT started_at FROM workout_sessions ORDER BY started_at"
        ).fetchall()
    assert [row[0] for row in stored] == [
        "2026-03-02T10:00:00-08:00",
        "2026-03-02T11:00:00-08:00",
    ]
    begun = service.begin_workout(scheduled=True, owner_id=owner_id, now=NOW)
    assert begun["orientation"] == "horizontal"
