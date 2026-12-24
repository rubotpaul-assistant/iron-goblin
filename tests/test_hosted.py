import json
from base64 import b64decode
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gym_tracker.db import Database
from gym_tracker.hosted import (
    EQUIPMENT_TOOL,
    HISTORY_IMPORT_TOOL,
    SAMPLE_TOOL,
    WEIGHT_CORRECTION_TOOL,
    HostedAuthorizer,
    create_hosted_app,
)
from gym_tracker.service import GymService
from gym_tracker.tracer_mcp import ACTIVE_TOOL, HISTORY_TOOL, RECORD_TOOL

ORIGIN = "https://mcp.example.test"
ENDPOINT = f"{ORIGIN}/workshop/iron-goblin/mcp"
ISSUER = "https://issuer.example.test"
AUTH = "http://accounts.example.test/api/internal/pilot/iron/authorize"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_iron_hosted_workout_isolated_and_revocable(tmp_path: Path) -> None:
    accounts = {
        "fixture-a": "e1983ba3-3de2-4822-ba81-a63c5ec74ec0",
        "fixture-b": "72d39b1f-5aaa-4470-a674-99a18f194b5c",
    }

    def authority(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == AUTH
        assert request.headers["X-Creekmasons-Service-Key"] == "fixture-service-key"
        presented = request.headers["Authorization"].removeprefix("Bearer ")
        if presented == "wrong-resource":
            return httpx.Response(401)
        if presented not in accounts:
            return httpx.Response(403)
        return httpx.Response(
            200,
            json={
                "account_id": accounts[presented],
                "time_zone": "Europe/London",
                "scopes": ["workouts:read", "workouts:write"],
            },
        )

    path = Path(__file__).resolve().parents[1] / "contracts" / "iron-tracer-openapi.json"
    service = GymService(Database(tmp_path / "iron.sqlite3"))
    with httpx.Client(transport=httpx.MockTransport(authority)) as upstream:
        authorizer = HostedAuthorizer(service, AUTH, "fixture-service-key", upstream)
        app = create_hosted_app(
            authorizer,
            json.loads(path.read_text()),
            audience=ENDPOINT,
            issuer=ISSUER,
            sample_enabled=True,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            assert (await client.get("/healthz")).json() == {"status": "ready"}
            unauthorized = await client.post("/workshop/iron-goblin/mcp")
            assert unauthorized.status_code == 401
            assert (
                "oauth-protected-resource/workshop/iron-goblin/mcp"
                in unauthorized.headers["WWW-Authenticate"]
            )
            client.headers["Authorization"] = "Bearer wrong-resource"
            assert (await client.post("/workshop/iron-goblin/mcp")).status_code == 401
            client.headers["Authorization"] = "Bearer fixture-a"
            async with (
                streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as session,
            ):
                handshake = await session.initialize()
                # Claude's limits: one inline PNG, 64 to 128 px, under 10 KB, in a serverInfo
                # under about 16,000 characters.
                icon = (handshake.serverInfo.icons or [])[0]
                png = b64decode(icon.src.removeprefix("data:image/png;base64,"))
                assert png[1:4] == b"PNG"
                assert (int.from_bytes(png[16:20]), int.from_bytes(png[20:24])) == (128, 128)
                assert len(png) < 10_000
                assert len(handshake.serverInfo.model_dump_json()) < 16_000
                assert "Iron Goblin" in (handshake.instructions or "")
                assert all(tool.title for tool in (await session.list_tools()).tools)
                initial = await session.call_tool(ACTIVE_TOOL, {})
                assert initial.structuredContent == {"workout": None}
                rejected = await session.call_tool(SAMPLE_TOOL, {"confirmed": 1})
                assert rejected.structuredContent == {"error": {"code": "CONFIRMATION_REQUIRED"}}
                assert not (await session.call_tool(SAMPLE_TOOL, {"confirmed": True})).isError
                workout = (await session.call_tool(ACTIVE_TOOL, {})).structuredContent["workout"]
                (prescription,) = workout["prescriptions"]
                values = {
                    "workout_id": workout["workout_id"],
                    "prescription_id": prescription["prescription_id"],
                    "expected_exercise_id": prescription["exercise_id"],
                    "unit": prescription["unit"],
                    "sets": [{"reps": 5, "load": "50"}] * 3,
                    "final_set_rir": 1,
                    "idempotency_key": "fixture-retry",
                }
                result = await session.call_tool(RECORD_TOOL, values)
                assert not result.isError
                retry = await session.call_tool(RECORD_TOOL, values)
                assert retry.structuredContent == result.structuredContent
                history = await session.call_tool(HISTORY_TOOL, {"day": "today"})
                (first,) = history.structuredContent["workouts"]
                assert len(first["sets"]) == 3

            client.headers["Authorization"] = "Bearer fixture-b"
            async with (
                streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as session,
            ):
                await session.initialize()
                history = await session.call_tool(HISTORY_TOOL, {})
                assert history.structuredContent == {"workouts": []}
                error = await session.call_tool(RECORD_TOOL, values)
                assert error.structuredContent == {
                    "error": {"code": "WORKOUT_OR_PRESCRIPTION_NOT_FOUND"},
                }

            del accounts["fixture-a"]
            client.headers["Authorization"] = "Bearer fixture-a"
            assert (await client.post("/workshop/iron-goblin/mcp")).status_code == 403
    with service.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM strength_audit_events").fetchone()[0] == 1


def _history_workout(notes: str = "") -> dict[str, object]:
    return {
        "source_workout_id": 41,
        "workout_date": "2026-03-02",
        "orientation": "horizontal",
        "status": "partial",
        "source": "scheduled",
        "progression_eligible": True,
        "started_at": "2026-03-02T08:00:00-08:00",
        "completed_at": None,
        "notes": notes,
        "exercises": [
            {
                "name": "Fixture Press",
                "category": "push",
                "orientation": "horizontal",
                "equipment_type": "machine",
                "performed_date": "2026-03-02",
                "sets": [
                    {
                        "set_number": 1,
                        "target_reps": 10,
                        "completed_reps": 10,
                        "weight": "80",
                        "unit": "lb",
                    },
                    {
                        "set_number": 2,
                        "target_reps": 10,
                        "completed_reps": 8,
                        "weight": "80",
                        "unit": "lb",
                        "rir": 0,
                        "technical_failure": True,
                        "notes": "grip",
                    },
                ],
            }
        ],
    }


EQUIPMENT = {
    "name": "Fixture stack",
    "equipment_type": "machine",
    "unit": "lb",
    "loads": ["95", "70", "80"],
    "progression_direction": "increase",
    "exercises": ["Fixture Press"],
}


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
async def test_iron_hosted_history_import_is_flagged_scoped_and_idempotent(
    tmp_path: Path, enabled: bool
) -> None:
    scopes = {
        "fixture-writer": ["workouts:read", "workouts:write"],
        "fixture-reader": ["workouts:read"],
    }

    def authority(request: httpx.Request) -> httpx.Response:
        presented = request.headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(
            200,
            json={
                "account_id": "e1983ba3-3de2-4822-ba81-a63c5ec74ec0",
                "time_zone": "America/Los_Angeles",
                "scopes": scopes[presented],
            },
        )

    path = Path(__file__).resolve().parents[1] / "contracts" / "iron-tracer-openapi.json"
    service = GymService(Database(tmp_path / "iron.sqlite3"))
    with httpx.Client(transport=httpx.MockTransport(authority)) as upstream:
        app = create_hosted_app(
            HostedAuthorizer(service, AUTH, "fixture-service-key", upstream),
            json.loads(path.read_text()),
            audience=ENDPOINT,
            issuer=ISSUER,
            history_import_enabled=enabled,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
        ):
            client.headers["Authorization"] = "Bearer fixture-writer"
            async with (
                streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as session,
            ):
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert (HISTORY_IMPORT_TOOL in names) is enabled
                assert (EQUIPMENT_TOOL in names) is enabled
                assert (WEIGHT_CORRECTION_TOOL in names) is enabled
                request = {"source": "fixture", "workout": _history_workout()}
                first = await session.call_tool(HISTORY_IMPORT_TOOL, request)
                if not enabled:
                    assert first.isError
                    assert (await session.call_tool(EQUIPMENT_TOOL, EQUIPMENT)).isError
                    stray = {"workout_id": 1, "prescription_id": 1, "expected_revision": 0}
                    stray["sets"] = [{"set_number": 1, "weight": "85"}]
                    assert (await session.call_tool(WEIGHT_CORRECTION_TOOL, stray)).isError
                    return
                assert first.structuredContent["duplicate"] is False
                again = await session.call_tool(HISTORY_IMPORT_TOOL, request)
                assert again.structuredContent["duplicate"] is True
                assert (
                    again.structuredContent["workout_id"] == (first.structuredContent["workout_id"])
                )
                changed = {"source": "fixture", "workout": _history_workout("edited")}
                conflict = await session.call_tool(HISTORY_IMPORT_TOOL, changed)
                assert conflict.structuredContent == {"error": {"code": "HISTORY_IMPORT_CONFLICT"}}
                invalid = await session.call_tool(
                    HISTORY_IMPORT_TOOL, {"source": "Fixture", "workout": _history_workout()}
                )
                assert invalid.structuredContent == {"error": {"code": "INVALID_INPUT"}}
                future = _history_workout()
                future["workout_date"] = "2999-01-01"
                rejected = await session.call_tool(
                    HISTORY_IMPORT_TOOL, {"source": "fixture", "workout": future}
                )
                assert rejected.structuredContent["error"]["code"] == "INVALID_INPUT"
                equipment = await session.call_tool(EQUIPMENT_TOOL, EQUIPMENT)
                assert equipment.structuredContent["exercises"] == [
                    {
                        "exercise": "Fixture Press",
                        "last_weight": 80.0,
                        "last_weight_on_equipment": True,
                    }
                ]
                assert equipment.structuredContent["loads"] == [70.0, 80.0, 95.0]
                unknown = await session.call_tool(
                    EQUIPMENT_TOOL, EQUIPMENT | {"exercises": ["Nobody Lift"]}
                )
                assert unknown.structuredContent == {
                    "error": {"code": "INVALID_INPUT", "detail": "unknown exercise: Nobody Lift"}
                }
                malformed = await session.call_tool(EQUIPMENT_TOOL, EQUIPMENT | {"loads": ["-5"]})
                assert malformed.structuredContent == {"error": {"code": "INVALID_INPUT"}}
                listed = await session.call_tool(HISTORY_TOOL, {})
                (loaded,) = listed.structuredContent["workouts"]
                correction = {
                    "workout_id": loaded["workout_id"],
                    "prescription_id": loaded["sets"][0]["prescription_id"],
                    "expected_revision": loaded["sets"][0]["result_revision"],
                    "sets": [{"set_number": 2, "weight": "95"}],
                }
                corrected = await session.call_tool(WEIGHT_CORRECTION_TOOL, correction)
                assert [entry["weight"] for entry in corrected.structuredContent["sets"]] == [
                    80.0,
                    95.0,
                ]
                stale = await session.call_tool(WEIGHT_CORRECTION_TOOL, correction)
                assert stale.structuredContent == {"error": {"code": "WORKOUT_STATE_CONFLICT"}}
                absent = await session.call_tool(
                    WEIGHT_CORRECTION_TOOL, correction | {"prescription_id": 999}
                )
                assert absent.structuredContent == {
                    "error": {"code": "WORKOUT_OR_PRESCRIPTION_NOT_FOUND"}
                }
                off_stack = await session.call_tool(
                    WEIGHT_CORRECTION_TOOL,
                    correction
                    | {
                        "expected_revision": corrected.structuredContent["result_revision"],
                        "sets": [{"set_number": 1, "weight": "85"}],
                    },
                )
                assert off_stack.structuredContent["error"] == {
                    "code": "INVALID_INPUT",
                    "detail": "weight is not supported by the required equipment",
                }
                malformed = await session.call_tool(
                    WEIGHT_CORRECTION_TOOL, correction | {"sets": []}
                )
                assert malformed.structuredContent == {"error": {"code": "INVALID_INPUT"}}
                await session.call_tool(
                    WEIGHT_CORRECTION_TOOL,
                    correction
                    | {
                        "expected_revision": corrected.structuredContent["result_revision"],
                        "sets": [{"set_number": 2, "weight": "80"}],
                    },
                )
                history = await session.call_tool(HISTORY_TOOL, {})
                (stored,) = history.structuredContent["workouts"]
                assert [(entry["completed_reps"], entry["rir"]) for entry in stored["sets"]] == [
                    (10, None),
                    (8, 0),
                ]

            client.headers["Authorization"] = "Bearer fixture-reader"
            async with (
                streamable_http_client(ENDPOINT, http_client=client) as (incoming, outgoing, _),
                ClientSession(incoming, outgoing) as session,
            ):
                await session.initialize()
                denied = await session.call_tool(HISTORY_IMPORT_TOOL, request)
                assert denied.structuredContent == {"error": {"code": "INSUFFICIENT_SCOPE"}}
                refused = await session.call_tool(EQUIPMENT_TOOL, EQUIPMENT)
                assert refused.structuredContent == {"error": {"code": "INSUFFICIENT_SCOPE"}}
                blocked = await session.call_tool(WEIGHT_CORRECTION_TOOL, correction)
                assert blocked.structuredContent == {"error": {"code": "INSUFFICIENT_SCOPE"}}
