"""Logging workouts that Iron didn't plan, through the hosted tool."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.hosted import (
    UNPLANNED_TOOL,
    AuthorizedOwner,
    HostedAuthorizer,
    create_hosted_app,
)
from gym_tracker.service import GymError, GymService
from gym_tracker.strength_replay import (
    StrengthDeletion,
    record_unplanned_workout_with_replay,
)
from gym_tracker.tracer_mcp import ACTIVE_TOOL, HISTORY_TOOL
from gym_tracker.unplanned_workout import UnplannedExercise, UnplannedWorkout, name_key

ORIGIN = "https://mcp.example.test"
ENDPOINT = f"{ORIGIN}/workshop/iron-goblin/mcp"
ACCOUNTS = {
    "fixture-a": ("e1983ba3-3de2-4822-ba81-a63c5ec74ec0", ["workouts:read", "workouts:write"]),
    "fixture-b": ("72d39b1f-5aaa-4470-a674-99a18f194b5c", ["workouts:read", "workouts:write"]),
    "fixture-reader": ("e1983ba3-3de2-4822-ba81-a63c5ec74ec0", ["workouts:read"]),
}
# Already December 30 in UTC, and still December 29 in the account's time zone.
NOW = datetime(2026, 12, 30, 4, tzinfo=UTC)
TODAY = "2026-12-29"
LOW_GRIT = {
    "idempotency_key": "low-grit-1",
    "exercises": [
        {"name": "push ups", "sets": [{"reps": 12}] * 3, "reps_left": 3},
        {"name": "air squats", "sets": [{"reps": 12}] * 3, "reps_left": 3},
    ],
    "notes": "Low grit",
}
Connect = Callable[[str], Any]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    return GymService(Database(tmp_path / "iron.sqlite3"))


@pytest.fixture
def connect(service: GymService, monkeypatch: pytest.MonkeyPatch) -> Connect:
    monkeypatch.setattr(AuthorizedOwner, "now", lambda _self: NOW)

    def authority(request: httpx.Request) -> httpx.Response:
        account, scopes = ACCOUNTS[request.headers["Authorization"].removeprefix("Bearer ")]
        zone = "America/Los_Angeles"
        return httpx.Response(
            200, json={"account_id": account, "time_zone": zone, "scopes": scopes}
        )

    contract = Path(__file__).resolve().parents[1] / "contracts" / "iron-tracer-openapi.json"

    @asynccontextmanager
    async def session(token: str) -> AsyncIterator[ClientSession]:
        with httpx.Client(transport=httpx.MockTransport(authority)) as upstream:
            app = create_hosted_app(
                HostedAuthorizer(service, "http://accounts.example.test", "key", upstream),
                json.loads(contract.read_text()),
                audience=ENDPOINT,
                issuer="https://issuer.example.test",
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=ORIGIN,
                    headers={"Authorization": f"Bearer {token}"},
                ) as client,
                streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as opened,
            ):
                await opened.initialize()
                yield opened

    return session


def _owner(service: GymService) -> int:
    with service.database.connect() as connection:
        slug = f"pilot-{ACCOUNTS['fixture-a'][0]}"
        connection.execute(
            "INSERT INTO users(slug,display_name) VALUES(?,'Pilot') ON CONFLICT DO NOTHING",
            (slug,),
        )
        return int(connection.execute("SELECT id FROM users WHERE slug=?", (slug,)).fetchone()[0])


def _catalog(service: GymService) -> int:
    """Give the account two bodyweight exercises, and a barbell squat with its loads."""
    owner_id = _owner(service)
    for name, category, orientation, equipment in (
        ("Push-Up", Category.PUSH, Orientation.HORIZONTAL, "bodyweight"),
        ("Bodyweight Squat", Category.LEGS, Orientation.VERTICAL, "bodyweight"),
        ("Barbell Back Squat", Category.LEGS, Orientation.VERTICAL, "barbell"),
    ):
        service.add_exercise(name, category, orientation, equipment, owner_id=owner_id)
    service.set_exercise_equipment(
        "Rack",
        "barbell",
        tuple(Decimal(load) for load in (45, 65, 85, 95, 115)),
        ("Barbell Back Squat",),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    return owner_id


def _one(name: str, key: str = "key", **more: Any) -> dict[str, Any]:
    given = {"sets": [{"reps": 5}]} | more
    return {"idempotency_key": key, "exercises": [{"name": name, **given}]}


def _count(service: GymService, table: str) -> int:
    with service.database.connect() as connection:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608


@pytest.mark.anyio
async def test_everyday_words_become_one_completed_workout(
    service: GymService, connect: Connect
) -> None:
    _catalog(service)
    async with connect("fixture-a") as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert tools[UNPLANNED_TOOL].annotations.readOnlyHint is False
        logged = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        assert not logged.isError
        assert json.loads(logged.content[0].text) == logged.structuredContent
        answer = logged.structuredContent
        assert (answer["local_date"], answer["status"]) == (TODAY, "completed")
        assert [entry["exercise"] for entry in answer["exercises"]] == [
            "Push-Up",
            "Bodyweight Squat",
        ]
        assert not any(entry["new_exercise"] for entry in answer["exercises"])
        history = (await session.call_tool(HISTORY_TOOL, {"day": "today"})).structuredContent
    (workout,) = history["workouts"]
    assert (workout["workout_id"], workout["local_date"]) == (answer["workout_id"], TODAY)
    assert [
        (entry["completed_reps"], entry["weight"], entry["unit"], entry["rir"])
        for entry in workout["sets"]
    ] == [(12, 0, "lb", None), (12, 0, "lb", None), (12, 0, "lb", 3)] * 2


@pytest.mark.anyio
async def test_a_retry_never_records_twice(service: GymService, connect: Connect) -> None:
    owner_id = _catalog(service)
    async with connect("fixture-a") as session:
        first = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        again = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        assert again.structuredContent == first.structuredContent
        assert (_count(service, "sets"), _count(service, "strength_audit_events")) == (6, 2)
        # Another chat doesn't know the first key.
        other_chat = LOW_GRIT | {"idempotency_key": "low-grit-2"}
        refused = await session.call_tool(UNPLANNED_TOOL, other_chat)
        assert refused.isError
        assert refused.structuredContent == {
            "error": {
                "code": "POSSIBLE_DUPLICATE",
                "exercises": ["Push-Up", "Bodyweight Squat"],
                "local_date": TODAY,
            }
        }
        reused = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT | {"notes": "Changed"})
        assert reused.structuredContent == {"error": {"code": "IDEMPOTENCY_KEY_REUSED"}}
        assert _count(service, "sets") == 6
        confirmed = other_chat | {"repeat_confirmed": True}
        assert not (await session.call_tool(UNPLANNED_TOOL, confirmed)).isError
        assert _count(service, "sets") == 12

        # A deleted workout stays deleted when an old request arrives again.
        deletion = StrengthDeletion(b"x" * 32)
        preview = deletion.prepare_workout(
            service, owner_id, first.structuredContent["workout_id"], now=NOW
        )
        deletion.confirm_workout(service, owner_id, preview, "delete", uuid4(), now=NOW)
        late = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        assert late.isError
        assert _count(service, "sets") == 6


def test_a_retry_after_midnight_replays_the_first_day(service: GymService) -> None:
    owner_id = _catalog(service)
    workout = UnplannedWorkout((UnplannedExercise("Push-Up", ((12, None),)),))
    zone = ZoneInfo("America/Los_Angeles")
    answers = [
        record_unplanned_workout_with_replay(
            service, owner_id, workout, "key", uuid4(), time_zone=zone, now=now
        )
        for now in (NOW, datetime(2026, 12, 30, 9, tzinfo=UTC))
    ]
    assert answers[0] == answers[1]
    assert _count(service, "workout_sessions") == 1


@pytest.mark.anyio
async def test_the_active_workout_and_the_cycle_stay_as_they_are(
    service: GymService, connect: Connect
) -> None:
    owner_id = _catalog(service)
    morning = datetime(2026, 12, 29, 16, tzinfo=UTC)
    planned = service.begin_workout(scheduled=True, owner_id=owner_id, now=morning)
    assert planned["orientation"] == "vertical"
    async with connect("fixture-a") as session:
        before = (await session.call_tool(ACTIVE_TOOL, {})).structuredContent
        assert before["workout"]["workout_id"] == planned["workout_id"]
        assert not (await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)).isError
        assert (await session.call_tool(ACTIVE_TOOL, {})).structuredContent == before
    service.skip_workout(owner_id=owner_id)
    following = service.begin_workout(
        scheduled=True, owner_id=owner_id, now=datetime(2026, 12, 31, 16, tzinfo=UTC)
    )
    assert following["orientation"] == "horizontal"
    (push_up,) = following["recommendations"]
    assert (push_up["exercise"], push_up["reps"]) == ("Push-Up", 14)


@pytest.mark.anyio
async def test_weighted_sets_count_for_the_next_planned_weight(
    service: GymService, connect: Connect
) -> None:
    owner_id = _catalog(service)
    lifted = {"sets": [{"reps": 5, "weight": "85"}] * 3, "unit": "lb", "reps_left": 1}
    async with connect("fixture-a") as session:
        logged = await session.call_tool(
            UNPLANNED_TOOL, _one("barbell back squats", **lifted) | {"workout_date": "2026-12-27"}
        )
    assert logged.structuredContent["local_date"] == "2026-12-27"
    # Both leg lifts are due, and the one never done comes first.
    service.begin_workout(scheduled=True, owner_id=owner_id, now=NOW)
    service.substitute_exercise("Barbell Back Squat", owner_id=owner_id)
    (squat,) = service.current_workout(owner_id=owner_id)["recommendations"]
    assert (squat["exercise"], squat["weight"]) == ("Barbell Back Squat", 95)


@pytest.mark.anyio
async def test_an_unknown_name_offers_the_known_ones_or_adds_a_new_one(
    service: GymService, connect: Connect
) -> None:
    _catalog(service)
    async with connect("fixture-a") as session:
        unknown = await session.call_tool(UNPLANNED_TOOL, _one("walking lunges"))
        assert unknown.structuredContent == {
            "error": {
                "code": "UNKNOWN_EXERCISE",
                "exercise": "walking lunges",
                "known_exercises": ["Barbell Back Squat", "Bodyweight Squat", "Push-Up"],
            }
        }
        assert _count(service, "workout_sessions") == 0
        lunges = {"category": "legs", "orientation": "vertical", "equipment_type": "bodyweight"}
        added = await session.call_tool(UNPLANNED_TOOL, _one("walking lunges", new_exercise=lunges))
        (entry,) = added.structuredContent["exercises"]
        assert (entry["exercise"], entry["new_exercise"]) == ("Walking Lunges", True)
        later = _one("Walking lunge", "later", sets=[{"reps": 9}])
        (known,) = (await session.call_tool(UNPLANNED_TOOL, later)).structuredContent["exercises"]
        assert (known["exercise_id"], known["new_exercise"]) == (entry["exercise_id"], False)
    async with connect("fixture-b") as session:
        private = await session.call_tool(UNPLANNED_TOOL, _one("walking lunges"))
        assert private.structuredContent["error"]["known_exercises"] == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("request_input", "detail"),
    [
        (_one("Barbell Back Squat"), "Barbell Back Squat: give the weight of every set"),
        (
            _one("Barbell Back Squat", sets=[{"reps": 5, "weight": "45"}]),
            "Barbell Back Squat: say whether the weight is in lb or kg",
        ),
        (
            _one("Barbell Back Squat", sets=[{"reps": 5, "weight": "45"}], unit="kg"),
            "Barbell Back Squat is recorded in lb, so convert the weight",
        ),
        (
            _one("Push-Up") | {"workout_date": "2026-12-30"},
            "the workout date must be between 2000-01-01 and today, 2026-12-29",
        ),
        (
            {"idempotency_key": "key", "exercises": [*_one("Push-Up")["exercises"]] * 2},
            "list each exercise once, with all of its sets",
        ),
        (
            _one("Push-Up", sets=[{"reps": 5, "weight": 45}]),
            "exercises.0.sets.0.weight: Input should be a valid string",
        ),
    ],
)
async def test_a_problem_is_explained_and_saves_nothing(
    service: GymService, connect: Connect, request_input: dict[str, Any], detail: str
) -> None:
    _catalog(service)
    async with connect("fixture-a") as session:
        refused = await session.call_tool(UNPLANNED_TOOL, request_input)
    assert refused.isError
    assert refused.structuredContent == {"error": {"code": "INVALID_INPUT", "detail": detail}}
    assert _count(service, "workout_sessions") == 0


@pytest.mark.anyio
async def test_logging_needs_write_permission_and_a_working_database(
    service: GymService, connect: Connect
) -> None:
    _catalog(service)
    async with connect("fixture-reader") as session:
        denied = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        assert denied.structuredContent == {"error": {"code": "INSUFFICIENT_SCOPE"}}
    async with connect("fixture-a") as session:
        with service.database.connect() as connection:
            connection.execute("DROP TABLE sets")
        failed = await session.call_tool(UNPLANNED_TOOL, LOW_GRIT)
        assert failed.structuredContent == {"error": {"code": "UNAVAILABLE"}}
    assert _count(service, "workout_sessions") == 0


@pytest.mark.parametrize(
    "workout",
    [
        UnplannedWorkout(()),
        UnplannedWorkout((UnplannedExercise(" ", ((5, None),)),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ()),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((-1, None),)),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((5, Decimal("NaN")),), "lb"),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((5, None),), "stone"),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((5, None),), reps_left=4),)),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((5, None),)),), notes="x" * 2001),
        UnplannedWorkout((UnplannedExercise("Push-Up", ((5, None),)),), date(1999, 12, 31)),
    ],
)
def test_the_service_checks_values_itself(service: GymService, workout: UnplannedWorkout) -> None:
    owner_id = _catalog(service)
    with pytest.raises(GymError):
        record_unplanned_workout_with_replay(
            service, owner_id, workout, "key", uuid4(), time_zone=ZoneInfo("Asia/Tokyo")
        )
    assert _count(service, "workout_sessions") == 0


def test_names_keep_letters_from_any_alphabet() -> None:
    assert name_key("Push-Ups") == name_key("pushup") == "pushup"
    assert name_key("Жим лёжа") != name_key("Тяга")
