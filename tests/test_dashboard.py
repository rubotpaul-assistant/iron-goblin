"""The dashboard tool, its data and the page that draws it."""

import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import TextContent, TextResourceContents
from pydantic import AnyUrl

from gym_tracker.dashboard import (
    DASHBOARD_TOOL,
    LINK,
    PAGE_META,
    PAGE_TYPE,
    PAGE_URI,
    dashboard,
    page_html,
    summary,
)
from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.hosted import HostedAuthorizer, create_hosted_app
from gym_tracker.service import GymService, WorkoutLift

# The page is built in Geoffe-Ga/geoffe-gallinger (workshop-dashboard/). Copy a new
# build here and update this hash together; don't edit the copy.
PAGE_SHA256 = "3690f526e55f58163a6cde58960ae4057913e32f6e50fd439b4412417261fd15"
ORIGIN = "https://mcp.example.test"
ENDPOINT = f"{ORIGIN}/workshop/iron-goblin/mcp"
ACCOUNT = "e1983ba3-3de2-4822-ba81-a63c5ec74ec0"
RECORD = {"label": "Record this lift", "say": "I'd like to record my next lift."}
HISTORY = {"label": "Past workouts", "say": "Show me my past workouts."}
EMPTY = {
    "version": 1,
    "goblin": "iron",
    "empty": True,
    "main": None,
    "line": "No workout lined up",
    "bubbles": [],
    "action": HISTORY,
    "link": LINK,
}


def lift(name: str, status: str = "prescribed", weight: float | None = 95) -> WorkoutLift:
    return WorkoutLift(name, status, weight, "lb")


def test_the_page_is_an_unedited_copy() -> None:
    page = Path(__file__).resolve().parents[1] / "gym_tracker" / "goblin-dashboard.html"
    assert hashlib.sha256(page.read_bytes()).hexdigest() == PAGE_SHA256


def test_a_workout_in_progress() -> None:
    data = dashboard(
        [
            lift("Back squat", "completed"),
            lift("Bent-over row", "completed", 62.5),
            lift("Shoulder press", weight=40),
        ]
    )
    assert data == {
        "version": 1,
        "goblin": "iron",
        "empty": False,
        "main": {"value": "2 of 3", "label": "lifts done"},
        "line": "Shoulder press is next",
        "bubbles": [
            {"glyph": "barbell", "value": "95 lb", "label": "Back squat"},
            {"glyph": "kettle", "value": "62.5 lb", "label": "Bent-over row"},
            {"glyph": "dumbbell", "value": "40 lb", "label": "Shoulder press"},
        ],
        "action": RECORD,
        "link": LINK,
    }
    assert summary(data) == (f"2 of 3 lifts done. Shoulder press is next. Dashboard: {LINK}")


def test_no_workout() -> None:
    assert dashboard([]) == EMPTY
    assert summary(EMPTY) == f"No workout lined up. Dashboard: {LINK}"


def test_a_finished_workout_of_one() -> None:
    data = dashboard([lift("Dip", "completed", 0)])
    assert data["main"] == {"value": "1 of 1", "label": "lift done"}
    assert data["line"] == "All done for this one"
    assert data["bubbles"] == [{"glyph": "barbell", "value": "Body", "label": "Dip"}]
    assert data["action"] == HISTORY


def test_a_skipped_lift_is_neither_done_nor_next() -> None:
    skipped = lift("Row", "skipped")
    data = dashboard([skipped, lift("Squat")])
    assert data["main"]["value"] == "0 of 2"
    assert data["line"] == "Squat is next"
    data = dashboard([skipped, lift("Squat", "completed")])
    assert data["main"]["value"] == "1 of 2"
    assert data["line"] == "Nothing left for this one"
    assert data["action"] == HISTORY


@pytest.mark.parametrize(
    ("done", "shown"),
    [(0, "ABC"), (1, "ABC"), (2, "BCD"), (3, "CDE"), (4, "CDE"), (5, "CDE")],
)
def test_a_long_workout_shows_the_lifts_around_the_next_one(done: int, shown: str) -> None:
    lifts = [
        lift(name, "completed" if index < done else "prescribed")
        for index, name in enumerate("ABCDE")
    ]
    assert "".join(bubble["label"] for bubble in dashboard(lifts)["bubbles"]) == shown


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("Twenty two characters.", "Twenty two characters."),
        ("Single arm dumbbell bench press", "Single arm dumbbell…"),
        ("Single arm machine rows on a bench", "Single arm machine…"),
        ("Pneumonoultramicroscopic", "Pneumonoultramicrosco…"),
        ("  Goblet \n squat ", "Goblet squat"),
    ],
)
def test_long_names_are_cut_at_a_word(name: str, label: str) -> None:
    data = dashboard([lift(name)])
    assert data["bubbles"][0]["label"] == label
    assert data["line"] == f"{label} is next"
    assert len(label) <= 22


@pytest.mark.parametrize(
    ("weight", "value"),
    [
        (None, "You pick"),
        (0, "Body"),
        (100, "100 lb"),
        (97.5, "97.5 lb"),
        (1.125, "1.125 lb"),
        (1050, "1,050 lb"),
    ],
)
def test_weights_read_plainly(weight: float | None, value: str) -> None:
    assert dashboard([lift("Squat", weight=weight)])["bubbles"][0]["value"] == value


def test_an_enormous_weight_still_fits() -> None:
    assert len(dashboard([lift("Squat", weight=1e300)])["bubbles"][0]["value"]) <= 22


def seed(service: GymService, owner_id: int) -> None:
    """Set up one made-up lift per category."""
    for name, category in (
        ("fixture press", Category.PUSH),
        ("fixture pull", Category.PULL),
        ("fixture squat", Category.LEGS),
    ):
        service.add_equipment(
            f"{name} machine",
            "machine",
            Decimal(10),
            Decimal(200),
            Decimal(5),
            owner_id=owner_id,
        )
        service.add_exercise(
            name,
            category,
            Orientation.VERTICAL,
            "machine",
            equipment_name=f"{name} machine",
            owner_id=owner_id,
        )


def contents(service: GymService) -> list[str]:
    with service.database.connect() as connection:
        return list(connection.iterdump())


@asynccontextmanager
async def connect(service: GymService, scopes: list[str]) -> AsyncIterator[ClientSession]:
    def authority(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"account_id": ACCOUNT, "time_zone": "Europe/London", "scopes": scopes},
        )

    contract = Path(__file__).resolve().parents[1] / "contracts" / "iron-tracer-openapi.json"
    with httpx.Client(transport=httpx.MockTransport(authority)) as upstream:
        app = create_hosted_app(
            HostedAuthorizer(service, "http://accounts.example.test/", "fixture-key", upstream),
            json.loads(contract.read_text()),
            audience=ENDPOINT,
            issuer="https://issuer.example.test",
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=ORIGIN,
                headers={"Authorization": "Bearer fixture"},
            ) as client,
            streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
            ClientSession(incoming, outgoing) as session,
        ):
            yield session


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def service(tmp_path: Path) -> GymService:
    return GymService(Database(tmp_path / "iron.sqlite3"))


@pytest.fixture
def owner_id(service: GymService) -> int:
    with service.database.connect() as connection:
        connection.execute(
            "INSERT INTO users(slug,display_name) VALUES(?,'Pilot account')", (f"pilot-{ACCOUNT}",)
        )
        return int(connection.execute("SELECT MAX(id) FROM users").fetchone()[0])


async def show(session: ClientSession) -> dict[str, Any]:
    result = await session.call_tool(DASHBOARD_TOOL, {})
    assert not result.isError
    (text,) = result.content
    assert isinstance(text, TextContent)
    assert result.structuredContent is not None
    assert text.text == summary(result.structuredContent)
    return result.structuredContent


@pytest.mark.anyio
async def test_a_chat_can_show_the_card(service: GymService, owner_id: int) -> None:
    """Follow the tool to its page the way an MCP Apps host does, with read access only."""
    async with connect(service, ["workouts:read"]) as session:
        handshake = await session.initialize()
        assert handshake.capabilities.resources is not None
        assert DASHBOARD_TOOL in (handshake.instructions or "")
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        tool = tools[DASHBOARD_TOOL]
        assert tool.title == "Show the dashboard"
        assert tool.meta == {"ui": {"resourceUri": PAGE_URI}}
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint
        assert "required" not in tool.inputSchema

        resources = (await session.list_resources()).resources
        assert [str(resource.uri) for resource in resources] == [PAGE_URI]
        (page,) = (await session.read_resource(AnyUrl(PAGE_URI))).contents
        assert isinstance(page, TextResourceContents)
        assert page.mimeType == PAGE_TYPE
        assert page.meta == PAGE_META
        assert page.text == page_html()
        with pytest.raises(McpError, match="Resource not found"):
            await session.read_resource(AnyUrl("ui://iron-goblin/other.html"))

        assert await show(session) == EMPTY
        refused = await session.call_tool(DASHBOARD_TOOL, {"account_id": 1})
        assert refused.isError
        assert refused.structuredContent == {"error": {"code": "INVALID_INPUT"}}


@pytest.mark.anyio
async def test_the_dashboard_and_its_page_need_the_read_scope(service: GymService) -> None:
    async with connect(service, ["workouts:write"]) as session:
        await session.initialize()
        denied = await session.call_tool(DASHBOARD_TOOL, {})
        assert denied.isError
        assert denied.structuredContent == {"error": {"code": "INSUFFICIENT_SCOPE"}}
        with pytest.raises(McpError, match="INSUFFICIENT_SCOPE"):
            await session.list_resources()
        with pytest.raises(McpError, match="INSUFFICIENT_SCOPE"):
            await session.read_resource(AnyUrl(PAGE_URI))


@pytest.mark.anyio
async def test_the_dashboard_follows_the_workout_and_writes_nothing(
    service: GymService, owner_id: int
) -> None:
    seed(service, owner_id)
    service.begin_workout(scheduled=True, owner_id=owner_id)
    weights = (Decimal(80), Decimal(90), Decimal(95))
    service.log_exercise("fixture press", weights, (5, 5, 4), final_rir=3, owner_id=owner_id)
    with service.database.connect() as connection:
        connection.execute("UPDATE workout_sessions SET notes='private note'")
        connection.execute("UPDATE exercises SET notes='private note'")
        connection.execute("UPDATE sets SET notes='private note',technical_failure=1")
        connection.execute(
            "UPDATE workout_exercises SET prescribed_weight=60 WHERE status='prescribed'"
        )
    before = contents(service)
    async with connect(service, ["workouts:read"]) as session:
        await session.initialize()
        data = await show(session)
    assert contents(service) == before
    assert data["main"] == {"value": "1 of 3", "label": "lifts done"}
    assert data["line"] == "Fixture Pull is next"
    assert [(bubble["value"], bubble["label"]) for bubble in data["bubbles"]] == [
        ("95 lb", "Fixture Press"),
        ("60 lb", "Fixture Pull"),
        ("60 lb", "Fixture Squat"),
    ]
    assert data["action"] == RECORD
    text = json.dumps(data).lower()
    assert not [word for word in ("note", "rir", "reps", "failure") if word in text]


@pytest.mark.anyio
async def test_a_storage_failure_is_a_plain_error(
    service: GymService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_owner_id: int) -> None:
        raise sqlite3.OperationalError("private path")

    monkeypatch.setattr(service, "active_scheduled_lifts", fail)
    async with connect(service, ["workouts:read"]) as session:
        await session.initialize()
        failed = await session.call_tool(DASHBOARD_TOOL, {})
    assert failed.isError
    assert failed.structuredContent == {"error": {"code": "UNAVAILABLE"}}
    assert "private path" not in failed.model_dump_json()


def test_only_this_accounts_scheduled_workout_counts(service: GymService, owner_id: int) -> None:
    seed(service, 1)
    service.begin_workout(scheduled=True, owner_id=1)
    assert len(service.active_scheduled_lifts(1)) == 3
    assert service.active_scheduled_lifts(owner_id) == ()
    seed(service, owner_id)
    service.begin_workout(owner_id=owner_id)
    assert service.active_scheduled_lifts(owner_id) == ()


def test_a_lift_without_its_own_weight_uses_the_last_result(service: GymService) -> None:
    seed(service, 1)
    service.begin_workout(scheduled=True)
    service.log_exercise("fixture press", Decimal(50), (5, 5, 5), final_rir=0)
    service.skip_workout()
    with service.database.connect() as connection:
        connection.execute("UPDATE workout_sessions SET source='manual',orientation='horizontal'")
    service.begin_workout(scheduled=True)
    with service.database.connect() as connection:
        connection.execute("UPDATE workout_exercises SET prescribed_weight=NULL")
    recommended = {
        row["exercise"]: row["weight"] for row in service.current_workout()["recommendations"]
    }
    lifts = service.active_scheduled_lifts(1)
    assert {entry.name: entry.weight for entry in lifts} == recommended
    assert lifts[0].weight is not None
