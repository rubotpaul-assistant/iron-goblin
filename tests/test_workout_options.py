"""Choosing, lining up and changing a planned workout, through the hosted tools."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gym_tracker.dashboard import DASHBOARD_TOOL
from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.hosted import (
    LINE_UP_TOOL,
    OPTIONS_TOOL,
    PREFERENCE_TOOL,
    SWAP_TOOL,
    UNPLANNED_TOOL,
    AuthorizedOwner,
    HostedAuthorizer,
    create_hosted_app,
)
from gym_tracker.lift_choices import Preference
from gym_tracker.lift_swaps import set_preference, swap_lift
from gym_tracker.service import GymService
from gym_tracker.tracer_mcp import ACTIVE_TOOL, HISTORY_TOOL, RECORD_TOOL

ORIGIN = "https://mcp.example.test"
ENDPOINT = f"{ORIGIN}/workshop/iron-goblin/mcp"
ACCOUNT = "e1983ba3-3de2-4822-ba81-a63c5ec74ec0"
EASTERN = "72d39b1f-5aaa-4470-a674-99a18f194b5c"
TOKENS = {
    "writer": (ACCOUNT, ["workouts:read", "workouts:write"]),
    "reader": (ACCOUNT, ["workouts:read"]),
    "eastern": (EASTERN, ["workouts:read", "workouts:write"]),
}
# Tuesday evening, December 29, in the account's time zone, and already Wednesday in UTC.
TUESDAY = datetime(2026, 12, 30, 4, tzinfo=UTC)
CATALOG = (
    ("Bench", Category.PUSH, Orientation.HORIZONTAL),
    ("Row", Category.PULL, Orientation.HORIZONTAL),
    ("Bridge", Category.LEGS, Orientation.HORIZONTAL),
    ("Dip", Category.PUSH, Orientation.VERTICAL),
    ("Pulldown", Category.PULL, Orientation.VERTICAL),
    ("Squat", Category.LEGS, Orientation.VERTICAL),
)
Result = dict[str, Any]


class Clock:
    now = TUESDAY

    def pass_days(self, days: int) -> None:
        self.now += timedelta(days=days)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(AuthorizedOwner, "now", lambda _self: clock.now)
    return clock


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    """Give the account one lift per category and orientation, on a 5 lb stack, never done."""
    service = GymService(Database(tmp_path / "iron.sqlite3"))
    with service.database.connect() as connection:
        connection.execute(
            "INSERT INTO users(slug,display_name) VALUES(?,'Pilot')", (f"pilot-{ACCOUNT}",)
        )
    owner_id = _owner(service)
    for name, category, orientation in CATALOG:
        service.add_exercise(name, category, orientation, "machine", owner_id=owner_id)
    service.set_exercise_equipment(
        "Stack",
        "machine",
        tuple(Decimal(load) for load in range(50, 105, 5)),
        tuple(name for name, *_ in CATALOG),
        unit="lb",
        progression_direction="increase",
        owner_id=owner_id,
    )
    return service


@pytest.fixture
def connect(service: GymService, clock: Clock) -> Callable[[str], Any]:
    def authority(request: httpx.Request) -> httpx.Response:
        account, scopes = TOKENS[request.headers["Authorization"].removeprefix("Bearer ")]
        zone = "America/New_York" if account == EASTERN else "America/Los_Angeles"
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
        query = "SELECT id FROM users WHERE slug=?"
        return int(connection.execute(query, (f"pilot-{ACCOUNT}",)).fetchone()[0])


def _sessions(service: GymService) -> list[tuple[str, str, str]]:
    with service.database.connect() as connection:
        rows = connection.execute(
            "SELECT orientation,status,local_date FROM workout_sessions ORDER BY id"
        )
        return [tuple(row) for row in rows]


async def _call(session: ClientSession, tool: str, arguments: Result | None = None) -> Result:
    answer = await session.call_tool(tool, arguments or {})
    assert not answer.isError, answer.structuredContent
    assert answer.structuredContent is not None
    return answer.structuredContent


async def _refusal(session: ClientSession, tool: str, arguments: Result) -> Result:
    answer = await session.call_tool(tool, arguments)
    assert answer.isError
    assert answer.structuredContent is not None
    error: Result = answer.structuredContent["error"]
    return error


async def _record(session: ClientSession, current: Result, load: str, count: int = 3) -> None:
    """Record the first lifts still to do, each as three sets of five with one rep left."""
    left = [lift for lift in current["lifts"] if lift["status"] == "prescribed"]
    for lift in left[:count]:
        await _call(
            session,
            RECORD_TOOL,
            {
                "workout_id": current["workout_id"],
                "prescription_id": lift["prescription_id"],
                "expected_exercise_id": lift["exercise_id"],
                "unit": lift["unit"],
                "sets": [{"reps": 5, "load": load}] * 3,
                "final_set_rir": 1,
                "idempotency_key": f"{current['workout_id']}-{lift['prescription_id']}",
            },
        )


def _names(lifts: list[Result]) -> list[str]:
    return [lift["exercise"] for lift in lifts]


def _weights(option: Result) -> list[float | None]:
    return [lift["weight"] for lift in option["lifts"]]


@pytest.mark.anyio
async def test_both_options_are_planned_without_saving_anything(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("reader") as session:
        plan = await _call(session, OPTIONS_TOOL)
    assert (plan["current"], plan["next_in_cycle"]) == (None, "vertical")
    horizontal, vertical = plan["options"]
    assert (horizontal["orientation"], vertical["orientation"]) == ("horizontal", "vertical")
    assert _names(horizontal["lifts"]) == ["Bench", "Row", "Bridge"]
    assert vertical["lifts"][0] == {
        "exercise": "Dip",
        "weight": None,
        "unit": "lb",
        "sets": 3,
        "reps": 5,
    }
    assert _sessions(service) == []


@pytest.mark.anyio
async def test_one_option_is_lined_up_on_tuesday_and_done_on_thursday(
    service: GymService, connect: Callable[[str], Any], clock: Clock
) -> None:
    async with connect("writer") as session:
        planned = await _call(session, OPTIONS_TOOL)
        lined_up = await _call(session, LINE_UP_TOOL)
        assert lined_up["current"]["state"] == "lined_up"
        assert [option["lined_up"] for option in lined_up["options"]] == [False, True]
        assert [option["lifts"] for option in lined_up["options"]] == [
            option["lifts"] for option in planned["options"]
        ]
        card = await _call(session, DASHBOARD_TOOL)
        assert (card["main"]["value"], card["line"]) == ("0 of 3", "Dip is next")

        clock.pass_days(2)
        # Another chat, on Thursday, finds the same workout with the IDs it needs.
        plan = await _call(session, OPTIONS_TOOL)
        assert plan == lined_up
        await _record(session, plan["current"], "60")
        history = await _call(session, HISTORY_TOOL, {"day": "today"})
        assert [workout["local_date"] for workout in history["workouts"]] == ["2026-12-31"]

        # The option not done left nothing behind, and it's the next one in the cycle.
        after = await _call(session, OPTIONS_TOOL)
        assert (after["current"]["state"], after["next_in_cycle"]) == ("finished", "horizontal")
        done = after["current"]["lifts"][0]
        assert (done["status"], done["weight"], "reps" in done) == ("completed", 60, False)
        assert _weights(after["options"][1]) == [65, 65, 65]
    assert _sessions(service) == [("vertical", "active", "2026-12-29")]


@pytest.mark.anyio
async def test_switching_leaves_one_workout_and_the_cycle_as_it_was(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("writer") as session:
        first = await _call(session, LINE_UP_TOOL)
        switched = await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"})
        assert _names(switched["current"]["lifts"]) == ["Bench", "Row", "Bridge"]
        assert switched["next_in_cycle"] == "vertical"
        assert _sessions(service) == [("horizontal", "active", "2026-12-29")]
        # A chat that didn't see the switch can't record the old lift in its place.
        old = first["current"]["lifts"][0]
        stale = {
            "workout_id": first["current"]["workout_id"],
            "prescription_id": old["prescription_id"],
            "expected_exercise_id": old["exercise_id"],
            "unit": "lb",
            "sets": [{"reps": 5, "load": "60"}] * 3,
            "final_set_rir": 1,
            "idempotency_key": "stale",
        }
        assert await _refusal(session, RECORD_TOOL, stale) == {"code": "WORKOUT_STATE_CONFLICT"}

        # Asking again, with or without the choice, changes nothing.
        assert await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"}) == switched
        assert await _call(session, LINE_UP_TOOL) == switched
        active = (await _call(session, ACTIVE_TOOL))["workout"]
        assert active["workout_id"] == switched["current"]["workout_id"]


@pytest.mark.anyio
async def test_a_workout_under_way_is_kept_until_they_are_done_with_it(
    service: GymService, connect: Callable[[str], Any], clock: Clock
) -> None:
    async with connect("writer") as session:
        await _record(session, (await _call(session, LINE_UP_TOOL))["current"], "60", count=2)
        clock.pass_days(3)
        for arguments in ({}, {"orientation": "vertical"}, {"orientation": "horizontal"}):
            assert await _refusal(session, LINE_UP_TOOL, arguments) == {
                "code": "WORKOUT_IN_PROGRESS",
                "orientation": "vertical",
                "lifts_recorded": 2,
                "lifts": 3,
            }
        plan = await _call(session, OPTIONS_TOOL)
        assert (plan["current"]["state"], plan["next_in_cycle"]) == ("in_progress", "horizontal")
        following = await _call(session, LINE_UP_TOOL, {"finish_current": True})
        assert following["current"]["orientation"] == "horizontal"
        assert _weights(following["options"][1]) == [65, 65, None]
    assert _sessions(service) == [
        ("vertical", "partial", "2026-12-29"),
        ("horizontal", "active", "2027-01-01"),
    ]


@pytest.mark.anyio
async def test_the_next_one_can_be_lined_up_right_after_finishing(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("writer") as session:
        await _record(session, (await _call(session, LINE_UP_TOOL))["current"], "60")
        following = await _call(session, LINE_UP_TOOL)
        assert following["current"]["orientation"] == "horizontal"
        # The account has one scheduled workout a day, so this one is for tomorrow. Done the
        # same evening, its results still count for today.
        await _record(session, following["current"], "70")
        history = await _call(session, HISTORY_TOOL, {"day": "today"})
        assert len(history["workouts"]) == 2
        await _call(session, LINE_UP_TOOL)
    assert _sessions(service) == [
        ("vertical", "completed", "2026-12-29"),
        ("horizontal", "completed", "2026-12-30"),
        ("vertical", "active", "2026-12-31"),
    ]
    with service.database.connect() as connection:
        (completed_at,) = connection.execute(
            "SELECT completed_at FROM workout_sessions WHERE id=1"
        ).fetchone()
    assert datetime.fromisoformat(completed_at) == TUESDAY


@pytest.mark.anyio
async def test_a_lined_up_workout_counts_from_the_day_it_is_done(
    connect: Callable[[str], Any], clock: Clock
) -> None:
    async with connect("writer") as session:
        lined_up = await _call(session, LINE_UP_TOOL)
        clock.pass_days(1)
        sets = [{"reps": 5, "weight": "90"}] * 3
        dips = {"name": "Dip", "unit": "lb", "reps_left": 1, "sets": sets}
        await _call(session, UNPLANNED_TOOL, {"idempotency_key": "k", "exercises": [dips]})
        clock.pass_days(1)
        await _record(session, lined_up["current"], "60", count=1)
        clock.pass_days(1)
        await _record(session, (await _call(session, OPTIONS_TOOL))["current"], "60")
        after = await _call(session, OPTIONS_TOOL)
        # Thursday's 60 lb dips are newer than Wednesday's 90 lb ones.
        assert after["options"][1]["lifts"][0]["weight"] == 65
        history = await _call(session, HISTORY_TOOL)
        assert [workout["local_date"] for workout in history["workouts"]] == [
            "2026-12-31",
            "2026-12-30",
        ]


@pytest.mark.anyio
async def test_a_workout_begun_by_hand_gives_way_to_a_planned_one(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    service.begin_workout(owner_id=_owner(service), now=TUESDAY)
    async with connect("writer") as session:
        assert (await _call(session, ACTIVE_TOOL))["workout"] is None
        await _call(session, LINE_UP_TOOL, {"orientation": "vertical"})
        assert (await _call(session, ACTIVE_TOOL))["workout"] is not None
    assert len(_sessions(service)) == 1


@pytest.mark.anyio
async def test_an_option_without_exercises_changes_nothing(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    with service.database.connect() as connection:
        connection.execute("UPDATE exercises SET active=0 WHERE orientation='horizontal'")
    async with connect("writer") as session:
        lined_up = await _call(session, LINE_UP_TOOL)
        refused = await _refusal(session, LINE_UP_TOOL, {"orientation": "horizontal"})
        assert refused == {"code": "NO_EXERCISES", "orientation": "horizontal"}
        assert await _call(session, OPTIONS_TOOL) == lined_up


@pytest.mark.anyio
async def test_access_input_and_storage_problems_are_plain_errors(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("reader") as session:
        assert await _refusal(session, LINE_UP_TOOL, {}) == {"code": "INSUFFICIENT_SCOPE"}
    async with connect("eastern") as session:
        plan = await _call(session, OPTIONS_TOOL)
        assert [option["lifts"] for option in plan["options"]] == [[], []]
    async with connect("writer") as session:
        invalid = {"code": "INVALID_INPUT"}
        assert await _refusal(session, OPTIONS_TOOL, {"orientation": "vertical"}) == invalid
        assert await _refusal(session, LINE_UP_TOOL, {"orientation": "mixed"}) == invalid
        assert _sessions(service) == []
        with service.database.connect() as connection:
            connection.execute("DROP TABLE sets")
        assert await _refusal(session, LINE_UP_TOOL, {}) == {"code": "UNAVAILABLE"}
    assert _sessions(service) == []


@pytest.mark.anyio
async def test_results_stay_in_order_in_another_time_zone(
    service: GymService, connect: Callable[[str], Any], clock: Clock
) -> None:
    with service.database.connect() as connection:
        connection.execute("UPDATE users SET slug=? WHERE id=?", (f"pilot-{EASTERN}", 3))
    async with connect("eastern") as session:
        await _record(session, (await _call(session, LINE_UP_TOOL))["current"], "60")
        clock.now += timedelta(hours=2)
        sets = [{"reps": 5, "weight": "90"}] * 3
        dips = {"name": "Dip", "unit": "lb", "reps_left": 1, "sets": sets}
        await _call(session, UNPLANNED_TOOL, {"idempotency_key": "k", "exercises": [dips]})
        after = await _call(session, OPTIONS_TOOL)
        assert after["options"][1]["lifts"][0]["weight"] == 95


def test_a_workout_whose_only_result_was_deleted_can_be_switched(service: GymService) -> None:
    owner_id = _owner(service)
    current = service.line_up_workout(owner_id, now=TUESDAY)["current"]
    service.log_exercise("Dip", Decimal(60), (5, 5, 5), final_rir=1, owner_id=owner_id)
    lift = current["lifts"][0]["prescription_id"]
    target = service.preview_exercise_deletion(owner_id, current["workout_id"], lift)
    with service.database.connect() as connection:
        service.delete_performed_exercise(connection, owner_id, target)
    plan = service.workout_options(owner_id)
    assert (plan["current"]["state"], plan["next_in_cycle"]) == ("lined_up", "vertical")
    # Its deletion is on record, so the workout is closed and not removed.
    service.line_up_workout(owner_id, Orientation.HORIZONTAL, now=TUESDAY)
    assert [status for _, status, _ in _sessions(service)] == ["skipped", "active"]


def _swap_out(plan: Result, place: int = 0, **more: str) -> Result:
    """Return the arguments that swap one lift of the current workout."""
    lift = plan["current"]["lifts"][place]
    return {
        "workout_id": plan["current"]["workout_id"],
        "prescription_id": lift["prescription_id"],
        "expected_exercise_id": lift["exercise_id"],
        **more,
    }


async def _mark(session: ClientSession, exercise: str, preference: str) -> Result:
    return await _call(session, PREFERENCE_TOOL, {"exercise": exercise, "preference": preference})


def _add_vertical(service: GymService, category: Category, *names: str) -> None:
    for name in names:
        service.add_exercise(
            name, category, Orientation.VERTICAL, "machine", owner_id=_owner(service)
        )


@pytest.mark.anyio
async def test_swapping_goes_round_every_lift_for_that_place(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    _add_vertical(service, Category.PUSH, "Overhead Press")
    async with connect("writer") as session:
        plan = await _call(session, LINE_UP_TOOL)
        others = plan["current"]["lifts"][0]["alternatives"]
        assert others[0] == "Overhead Press"
        assert len(others) == 4
        came_up = []
        for _ in range(5):
            swapped = await _call(session, SWAP_TOOL, _swap_out(await _call(session, OPTIONS_TOOL)))
            came_up.append(swapped["exercise"])
        assert came_up == [*others, "Dip"]
        after = await _call(session, OPTIONS_TOOL)
        assert _names(after["current"]["lifts"]) == ["Dip", "Pulldown", "Squat"]
        # Going past a lift doesn't add it to later plans.
        await _record(session, after["current"], "60")
        await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"})
        vertical = (await _call(session, OPTIONS_TOOL))["options"][1]
        assert _names(vertical["lifts"]) == ["Overhead Press", "Pulldown", "Squat"]


@pytest.mark.anyio
async def test_a_swapped_in_lift_is_recorded_and_then_planned(
    connect: Callable[[str], Any],
) -> None:
    async with connect("writer") as session:
        plan = await _call(session, LINE_UP_TOOL)
        swapped = await _call(session, SWAP_TOOL, _swap_out(plan, 2, exercise="leg press"))
        assert (swapped["exercise"], swapped["weight"], swapped["unit"]) == (
            "Leg Press",
            None,
            "lb",
        )
        assert swapped["replaced"] == {"exercise": "Squat", "preference": None}
        card = await _call(session, DASHBOARD_TOOL)
        assert card["bubbles"][2] == {
            "glyph": "dumbbell",
            "value": "You pick",
            "label": "Leg Press",
            "swap": {
                "name": "Leg Press",
                "workout_id": swapped["workout_id"],
                "prescription_id": swapped["prescription_id"],
                "exercise_id": swapped["exercise_id"],
            },
        }
        assert "alternatives" not in card["lift"]
        await _record(session, (await _call(session, OPTIONS_TOOL))["current"], "60")
        card = await _call(session, DASHBOARD_TOOL)
        assert not any("swap" in bubble for bubble in card["bubbles"])
        await _mark(session, "Squat", "banned")
        following = await _call(session, OPTIONS_TOOL)
        assert following["options"][1]["lifts"][2]["exercise"] == "Leg Press"


@pytest.mark.anyio
async def test_a_ban_holds_for_one_account_and_clears(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    # Both accounts see the shared lifts, and only one of them bans one.
    with service.database.connect() as connection:
        connection.execute("UPDATE exercises SET owner_id=NULL")
    _add_vertical(service, Category.PULL, "Chin-Up Machine")
    async with connect("writer") as session, connect("eastern") as other:
        theirs = await _call(other, LINE_UP_TOOL, {"orientation": "vertical"})
        await _call(session, LINE_UP_TOOL)
        await _mark(session, "Chin-Up Machine", "less_preferred")
        assert (await _mark(session, "pulldowns", "preferred"))["swapped"] is None
        plan = await _call(session, LINE_UP_TOOL)
        while plan["current"]["lifts"][1]["exercise"] != "Pulldown":
            await _call(session, SWAP_TOOL, _swap_out(plan, 1))
            plan = await _call(session, OPTIONS_TOOL)

        banned = await _mark(session, "Pulldown", "banned")
        assert banned["swapped"]["replaced"] == {"exercise": "Pulldown", "preference": "banned"}
        plan = await _call(session, OPTIONS_TOOL)
        lift = plan["current"]["lifts"][1]
        assert lift["exercise"] == "Neutral-Grip Lat Pulldown"
        assert "Pulldown" not in lift["alternatives"]
        # A lift they'd rather not do comes up last.
        assert lift["alternatives"][-1] == "Chin-Up Machine"
        assert plan["preferences"] == [
            {"exercise": "Chin-Up Machine", "preference": "less_preferred"},
            {"exercise": "Pulldown", "preference": "banned"},
        ]
        refused = await _refusal(session, SWAP_TOOL, _swap_out(plan, 1, exercise="Pulldown"))
        assert refused["code"] == "LIFT_UNAVAILABLE"
        # Iron plans the less preferred one, because the only other one is banned.
        await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"})
        plan = await _call(session, LINE_UP_TOOL, {"orientation": "vertical"})
        assert plan["current"]["lifts"][1]["exercise"] == "Chin-Up Machine"

        assert await _call(other, OPTIONS_TOOL) == theirs
        assert theirs["current"]["lifts"][1]["exercise"] == "Pulldown"

        cleared = await _mark(session, "Pulldown", "none")
        assert (cleared["preference"], cleared["swapped"]) == (None, None)
        await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"})
        plan = await _call(session, LINE_UP_TOOL, {"orientation": "vertical"})
        assert plan["current"]["lifts"][1]["exercise"] == "Pulldown"


@pytest.mark.anyio
async def test_two_names_for_one_lift_share_their_weight_and_their_mark(
    service: GymService, connect: Callable[[str], Any], clock: Clock
) -> None:
    _add_vertical(
        service, Category.PULL, "Reverse-Grip Lat Pulldown", "Underhand-Grip Lat Pulldown"
    )
    async with connect("writer") as session:
        plan = await _call(session, LINE_UP_TOOL)
        await _call(session, SWAP_TOOL, _swap_out(plan, 1, exercise="underhand grip lat pulldown"))
        await _record(session, (await _call(session, OPTIONS_TOOL))["current"], "80")
        clock.pass_days(1)
        await _mark(session, "Reverse-Grip Lat Pulldown", "preferred")
        plan = await _call(session, LINE_UP_TOOL, {"orientation": "vertical"})
        lift = plan["current"]["lifts"][1]
        assert (lift["exercise"], lift["weight"]) == ("Reverse-Grip Lat Pulldown", 80)
        assert "Underhand-Grip Lat Pulldown" not in lift["alternatives"]
        await _mark(session, "Underhand-Grip Lat Pulldown", "banned")
        plan = await _call(session, OPTIONS_TOOL)
        assert plan["current"]["lifts"][1]["exercise"] == "Pulldown"
        assert len(plan["preferences"]) == 1


@pytest.mark.anyio
async def test_a_swap_that_cannot_be_made_changes_nothing(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("reader") as session:
        for tool in (SWAP_TOOL, PREFERENCE_TOOL):
            assert await _refusal(session, tool, {}) == {"code": "INVALID_INPUT"}
        mark = {"exercise": "Dip", "preference": "banned"}
        assert await _refusal(session, PREFERENCE_TOOL, mark) == {"code": "INSUFFICIENT_SCOPE"}
    async with connect("writer") as session:
        plan = await _call(session, LINE_UP_TOOL)
        first = _swap_out(plan)
        unknown = await _refusal(session, SWAP_TOOL, first | {"exercise": "Handstand"})
        assert unknown["code"] == "UNKNOWN_EXERCISE"
        assert unknown["known_exercises"] == plan["current"]["lifts"][0]["alternatives"]
        for wrong in ("Dip", "Bench", "Hip Thrust"):
            refused = await _refusal(session, SWAP_TOOL, first | {"exercise": wrong})
            assert refused["code"] == "INVALID_INPUT"
        missing = await _refusal(session, SWAP_TOOL, first | {"workout_id": 99})
        assert missing == {"code": "WORKOUT_OR_PRESCRIPTION_NOT_FOUND"}
        unknown = await _refusal(
            session, PREFERENCE_TOOL, {"exercise": "Handstand", "preference": "banned"}
        )
        assert "Dip" in unknown["known_exercises"]
        assert await _call(session, OPTIONS_TOOL) == plan

        # A second tap that was on its way when the first one landed doesn't swap again.
        await _call(session, SWAP_TOOL, first)
        assert await _refusal(session, SWAP_TOOL, first) == {"code": "WORKOUT_STATE_CONFLICT"}
        current = (await _call(session, OPTIONS_TOOL))["current"]
        await _record(session, current, "60", count=1)
        done = _swap_out({"current": current})
        assert await _refusal(session, SWAP_TOOL, done) == {"code": "WORKOUT_STATE_CONFLICT"}
        with service.database.connect() as connection:
            connection.execute("DROP TABLE sets")
        assert await _refusal(session, SWAP_TOOL, done) == {"code": "UNAVAILABLE"}


@pytest.mark.anyio
async def test_the_last_lift_for_a_place_stays_even_when_banned(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    async with connect("writer") as session:
        plan = await _call(session, LINE_UP_TOOL)
        for name in plan["current"]["lifts"][2]["alternatives"]:
            await _mark(session, name, "banned")
        plan = await _call(session, OPTIONS_TOOL)
        assert "alternatives" not in plan["current"]["lifts"][2]
        assert await _refusal(session, SWAP_TOOL, _swap_out(plan, 2)) == {"code": "NO_OTHER_LIFT"}
        assert (await _mark(session, "Squat", "banned"))["swapped"] is None
        current = (await _call(session, OPTIONS_TOOL))["current"]
        assert _names(current["lifts"]) == ["Dip", "Pulldown", "Squat"]


def test_a_bodyweight_swap_needs_no_weight(service: GymService) -> None:
    owner_id = _owner(service)
    service.add_exercise(
        "Air Squat", Category.LEGS, Orientation.VERTICAL, "bodyweight", owner_id=owner_id
    )
    current = service.line_up_workout(owner_id, Orientation.VERTICAL, now=TUESDAY)["current"]
    lift = current["lifts"][2]
    assert (lift["exercise"], lift["weight"]) == ("Air Squat", None)
    ids = (current["workout_id"], lift["prescription_id"])
    away = swap_lift(service, owner_id, *ids, lift["exercise_id"], "Squat")
    back = swap_lift(service, owner_id, *ids, away["exercise_id"], "Bodyweight Squat")
    assert (back["exercise"], back["weight"]) == ("Air Squat", 0)


@pytest.mark.anyio
async def test_a_built_in_lift_steps_in_when_every_lift_for_a_place_is_banned(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    with service.database.connect() as connection:
        connection.execute("UPDATE exercises SET default_unit='kg'")
    async with connect("writer") as session:
        await _mark(session, "Pulldown", "banned")
        planned = (await _call(session, OPTIONS_TOOL))["options"][1]["lifts"][1]
        assert (planned["exercise"], planned["unit"]) == ("Neutral-Grip Lat Pulldown", "kg")
        assert service.search_exercises("Neutral")["matches"] == []
        plan = await _call(session, LINE_UP_TOOL)
        assert _names(plan["current"]["lifts"]) == ["Dip", "Neutral-Grip Lat Pulldown", "Squat"]
        assert plan["current"]["lifts"][1]["unit"] == "kg"


@pytest.mark.anyio
async def test_a_mark_covers_every_name_and_leaves_nothing_behind(
    service: GymService, connect: Callable[[str], Any]
) -> None:
    _add_vertical(service, Category.PULL, "Reverse-Grip Lat Pulldown")
    service.add_exercise(
        "Underhand-Grip Lat Pulldown",
        Category.PULL,
        Orientation.VERTICAL,
        "cable",
        owner_id=_owner(service),
    )
    async with connect("writer") as session:
        await _mark(session, "Reverse-Grip Lat Pulldown", "preferred")
        plan = await _call(session, LINE_UP_TOOL)
        assert plan["current"]["lifts"][1]["exercise"] == "Reverse-Grip Lat Pulldown"
        # The other name is on other equipment, but it's the same lift.
        banned = await _mark(session, "Underhand-Grip Lat Pulldown", "banned")
        assert banned["swapped"]["exercise"] == "Pulldown"
        assert len((await _call(session, OPTIONS_TOOL))["preferences"]) == 1
        await _mark(session, "Reverse-Grip Lat Pulldown", "none")

        # Iron plans a built-in lift while it's preferred, and stops when the mark goes.
        for mark, lift in (("preferred", "Leg Press"), ("none", "Squat")):
            await _mark(session, "leg press", mark)
            await _call(session, LINE_UP_TOOL, {"orientation": "horizontal"})
            plan = await _call(session, LINE_UP_TOOL, {"orientation": "vertical"})
            assert plan["current"]["lifts"][2]["exercise"] == lift


def test_deleting_a_result_clears_its_weight_from_the_other_name(service: GymService) -> None:
    owner_id = _owner(service)
    _add_vertical(service, Category.LEGS, "Air Squat", "Bodyweight Squat")
    set_preference(service, owner_id, "Air Squat", Preference.PREFERRED)
    done = service.line_up_workout(owner_id, Orientation.VERTICAL, now=TUESDAY)["current"]
    service.log_exercise("Air Squat", Decimal(60), (5, 5, 5), final_rir=0, owner_id=owner_id)
    set_preference(service, owner_id, "Bodyweight Squat", Preference.PREFERRED)
    after = service.line_up_workout(
        owner_id, Orientation.VERTICAL, finish_current=True, now=TUESDAY
    )
    assert after["current"]["lifts"][2]["weight"] == 60
    target = service.preview_exercise_deletion(
        owner_id, done["workout_id"], done["lifts"][2]["prescription_id"]
    )
    with service.database.connect() as connection:
        service.delete_performed_exercise(connection, owner_id, target)
    lift = service.workout_options(owner_id)["current"]["lifts"][2]
    assert (lift["exercise"], lift["weight"]) == ("Bodyweight Squat", None)
