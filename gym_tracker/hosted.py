"""Private Iron MCP process for the Creekmasons staging pilot."""

import json
import os
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from pydantic import (
    AnyUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
)
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from gym_tracker.dashboard import (
    DASHBOARD_TOOL,
    PAGE_META,
    PAGE_TYPE,
    PAGE_URI,
    TOOL,
    dashboard,
    page_html,
    summary,
)
from gym_tracker.db import Database
from gym_tracker.domain import Category, Orientation
from gym_tracker.history import HISTORY, LINE, SHOW_HISTORY_TOOL, first_day, history
from gym_tracker.history_import import (
    ExerciseClass,
    HistoryExercise,
    HistoryImportConflict,
    HistorySet,
    HistoryWorkout,
    import_history_workout,
)
from gym_tracker.identity import ICONS, INSTRUCTIONS, WEBSITE_URL
from gym_tracker.lift_choices import Preference
from gym_tracker.lift_swaps import NoOtherLift, UnavailableLift, set_preference, swap_lift
from gym_tracker.service import (
    GymError,
    GymService,
    NoExercises,
    StrengthWeightCorrection,
    WorkoutInProgress,
    WorkoutRecordNotFound,
    WorkoutStateConflict,
)
from gym_tracker.strength_replay import (
    IdempotencyKeyReused,
    RecordedResponse,
    record_unplanned_workout_with_replay,
)
from gym_tracker.tracer_auth import TracerAccessDenied, WorkoutScope
from gym_tracker.tracer_http import TracerHTTP
from gym_tracker.tracer_mcp import RECORD_TOOL, TracerMCP, forward_wsgi, make_tools
from gym_tracker.unplanned_workout import (
    PossibleDuplicate,
    UnknownExercise,
    UnplannedExercise,
    UnplannedWorkout,
)

UNPLANNED_TOOL = "iron_goblin_log_unplanned_workout"
OPTIONS_TOOL = "iron_goblin_get_workout_options"
LINE_UP_TOOL = "iron_goblin_line_up_workout"
SWAP_TOOL = "iron_goblin_swap_lift"
PREFERENCE_TOOL = "iron_goblin_set_exercise_preference"
SAMPLE_TOOL = "iron_goblin_stage_sample_workout"
HISTORY_IMPORT_TOOL = "iron_goblin_import_history_workout"
EQUIPMENT_TOOL = "iron_goblin_set_exercise_equipment"
WEIGHT_CORRECTION_TOOL = "iron_goblin_correct_set_weights"
RESOURCE_NOT_FOUND = -32002
_LOAD_PATTERN = r"^[0-9]{1,6}(\.[0-9]{1,3})?$"


class AccountDecision(BaseModel):
    account_id: UUID
    time_zone: str
    scopes: list[WorkoutScope]


class _ImportModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ImportSetInput(_ImportModel):
    set_number: StrictInt = Field(ge=1, le=20)
    target_reps: StrictInt = Field(ge=0, le=1000)
    completed_reps: StrictInt = Field(ge=0, le=1000)
    weight: StrictStr = Field(pattern=_LOAD_PATTERN)
    unit: Literal["lb", "kg"]
    rir: StrictInt | None = Field(default=None, ge=0, le=3)
    technical_failure: StrictBool = False
    notes: StrictStr = Field(default="", max_length=2000)


class ImportExerciseInput(_ImportModel):
    name: StrictStr = Field(min_length=1, max_length=100)
    category: Category
    orientation: Orientation
    equipment_type: StrictStr = Field(min_length=1, max_length=40)
    performed_date: date
    sets: list[ImportSetInput] = Field(min_length=1, max_length=20)


class ImportWorkoutInput(_ImportModel):
    source_workout_id: StrictInt = Field(ge=1, le=2**63 - 1)
    workout_date: date
    orientation: Literal["horizontal", "vertical", "mixed"]
    status: Literal["completed", "partial"]
    source: Literal["scheduled", "manual"]
    progression_eligible: StrictBool
    started_at: AwareDatetime
    completed_at: AwareDatetime | None = None
    notes: StrictStr = Field(default="", max_length=2000)
    exercises: list[ImportExerciseInput] = Field(min_length=1, max_length=20)


class ImportHistoryInput(_ImportModel):
    source: StrictStr = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    workout: ImportWorkoutInput

    def to_workout(self) -> HistoryWorkout:
        given = self.workout
        try:
            return HistoryWorkout(
                source_workout_id=given.source_workout_id,
                local_date=given.workout_date,
                orientation=given.orientation,
                status=given.status,
                source=given.source,
                progression_eligible=given.progression_eligible,
                started_at=given.started_at,
                completed_at=given.completed_at,
                notes=given.notes,
                exercises=tuple(
                    HistoryExercise(
                        name=exercise.name,
                        classification=ExerciseClass(
                            exercise.category, exercise.orientation, exercise.equipment_type
                        ),
                        performed_date=exercise.performed_date,
                        sets=tuple(
                            HistorySet(
                                entry.set_number,
                                entry.target_reps,
                                entry.completed_reps,
                                Decimal(entry.weight),
                                entry.unit,
                                entry.rir,
                                entry.technical_failure,
                                entry.notes,
                            )
                            for entry in exercise.sets
                        ),
                    )
                    for exercise in given.exercises
                ),
            )
        except InvalidOperation as exc:
            raise GymError("invalid load") from exc


class EquipmentSetupInput(_ImportModel):
    name: StrictStr = Field(min_length=1, max_length=100)
    equipment_type: StrictStr = Field(min_length=1, max_length=40)
    unit: Literal["lb", "kg"]
    loads: list[Annotated[StrictStr, Field(pattern=_LOAD_PATTERN)]] = Field(
        min_length=1, max_length=200
    )
    progression_direction: Literal["increase", "decrease"]
    exercises: list[Annotated[StrictStr, Field(min_length=1, max_length=100)]] = Field(
        min_length=1, max_length=20
    )


class SetWeightInput(_ImportModel):
    set_number: StrictInt = Field(ge=1, le=20)
    weight: StrictStr = Field(pattern=_LOAD_PATTERN)


class WeightCorrectionInput(_ImportModel):
    workout_id: StrictInt = Field(ge=1, le=2**63 - 1)
    prescription_id: StrictInt = Field(ge=1, le=2**63 - 1)
    expected_revision: StrictInt = Field(ge=0, le=2**63 - 1)
    sets: list[SetWeightInput] = Field(min_length=1, max_length=20)

    def to_correction(self) -> StrengthWeightCorrection:
        return StrengthWeightCorrection(
            self.workout_id,
            self.prescription_id,
            self.expected_revision,
            tuple((entry.set_number, Decimal(entry.weight)) for entry in self.sets),
        )


class UnplannedSetInput(_ImportModel):
    reps: StrictInt = Field(ge=0, le=1000)
    weight: StrictStr | None = Field(
        default=None,
        pattern=_LOAD_PATTERN,
        description="The weight as a decimal string, such as 22.5. Leave it out for bodyweight.",
    )


class NewExerciseInput(_ImportModel):
    category: Category
    orientation: Orientation = Field(description="The direction of the push or pull.")
    equipment_type: Literal[
        "bodyweight", "barbell", "dumbbell", "kettlebell", "machine", "cable", "band", "other"
    ]


class UnplannedExerciseInput(_ImportModel):
    name: StrictStr = Field(
        min_length=1,
        max_length=100,
        description="The exercise in the person's own words, such as push-ups or air squats.",
    )
    sets: list[UnplannedSetInput] = Field(
        min_length=1, max_length=20, description="Every set, in the order it was done."
    )
    unit: Literal["lb", "kg"] | None = Field(
        default=None, description="Needed when any set has a weight."
    )
    reps_left: StrictInt | None = Field(
        default=None,
        ge=0,
        le=3,
        description="How many more reps the person could have done on the last set. 3 means "
        "three or more. Leave it out if they didn't say.",
    )
    new_exercise: NewExerciseInput | None = Field(
        default=None,
        description="Only after UNKNOWN_EXERCISE, when none of the known exercises is the one "
        "they did. It adds the exercise to those Iron can plan.",
    )


class UnplannedWorkoutInput(_ImportModel):
    idempotency_key: StrictStr = Field(
        pattern=r"^[!-~]{1,128}$",
        description="A new key for each workout. Send the same key again on a retry.",
    )
    exercises: list[UnplannedExerciseInput] = Field(
        min_length=1, max_length=20, description="Each exercise once, with all of its sets."
    )
    workout_date: date | None = Field(
        default=None, description="The day it was done. Leave it out for today."
    )
    notes: StrictStr = Field(default="", max_length=2000)
    repeat_confirmed: StrictBool = Field(
        default=False,
        description="True only after POSSIBLE_DUPLICATE, when the person says they did the same "
        "sets twice that day.",
    )

    def to_workout(self) -> UnplannedWorkout:
        return UnplannedWorkout(
            tuple(
                UnplannedExercise(
                    exercise.name,
                    tuple(
                        (entry.reps, None if entry.weight is None else Decimal(entry.weight))
                        for entry in exercise.sets
                    ),
                    exercise.unit,
                    exercise.reps_left,
                    None
                    if exercise.new_exercise is None
                    else ExerciseClass(
                        exercise.new_exercise.category,
                        exercise.new_exercise.orientation,
                        exercise.new_exercise.equipment_type,
                    ),
                )
                for exercise in self.exercises
            ),
            self.workout_date,
            self.notes,
        )


class LineUpInput(_ImportModel):
    orientation: Orientation | None = Field(
        default=None,
        description="The option the person chose. Leave it out if they didn't choose: a workout "
        "already lined up stays, or else the next one in the cycle is used.",
    )
    finish_current: StrictBool = Field(
        default=False,
        description="True only after WORKOUT_IN_PROGRESS, when the person says they're done with "
        "that workout. Its recorded lifts are kept.",
    )


class SwapLiftInput(_ImportModel):
    workout_id: StrictInt = Field(ge=1, le=2**63 - 1)
    prescription_id: StrictInt = Field(ge=1, le=2**63 - 1)
    expected_exercise_id: StrictInt = Field(
        ge=1, le=2**63 - 1, description="The exercise_id of the lift to swap out."
    )
    exercise: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="The lift the person asked for instead. Leave it out for the next alternative.",
    )


class PreferenceInput(_ImportModel):
    exercise: StrictStr = Field(
        min_length=1, max_length=100, description="The exercise in the person's own words."
    )
    preference: Literal["preferred", "less_preferred", "banned", "none"] = Field(
        description="preferred comes up before other lifts, less_preferred only when nothing "
        "else fits, and banned never. none clears the mark."
    )


class DecisionError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status


@dataclass(frozen=True)
class AuthorizedOwner:
    service: GymService
    owner_id: int
    time_zone: ZoneInfo
    scopes: frozenset[WorkoutScope]

    def now(self) -> datetime:
        return datetime.now(UTC)

    def context(self, _token: str | None, scope: WorkoutScope) -> tuple[int, ZoneInfo]:
        if scope not in self.scopes:
            raise TracerAccessDenied("INSUFFICIENT_SCOPE")
        return self.owner_id, self.time_zone

    def dashboard(self) -> dict[str, Any]:
        """Return this account's current workout as the dashboard page draws it."""
        self.context(None, WorkoutScope.READ)
        return dashboard(self.service.active_scheduled_lifts(self.owner_id))

    def history(self) -> dict[str, Any]:
        """Return this account's last year of lifts as the dashboard page draws them."""
        self.context(None, WorkoutScope.READ)
        today = self.now().astimezone(self.time_zone).date()
        return history(self.service.performed_lift_sets(self.owner_id, first_day(today), today))

    def sample(self) -> dict[str, Any]:
        self.context(None, WorkoutScope.WRITE)
        equipment_name = "Staging fixture machine"
        exercise_name = "Staging fixture press"
        if not self.service.search_exercises(exercise_name, owner_id=self.owner_id)["matches"]:
            self.service.add_equipment(
                equipment_name,
                "machine",
                Decimal(10),
                Decimal(100),
                Decimal(10),
                owner_id=self.owner_id,
            )
            self.service.add_exercise(
                exercise_name,
                Category.PUSH,
                Orientation.VERTICAL,
                "machine",
                equipment_name=equipment_name,
                owner_id=self.owner_id,
            )
        return self.service.begin_workout(scheduled=True, owner_id=self.owner_id)

    def workout_options(self) -> dict[str, Any]:
        """Plan both of this account's next workouts, and describe the current one."""
        self.context(None, WorkoutScope.READ)
        return self.service.workout_options(self.owner_id)

    def line_up(self, request: LineUpInput) -> dict[str, Any]:
        """Make one of the two planned workouts this account's current one."""
        self.context(None, WorkoutScope.WRITE)
        return self.service.line_up_workout(
            self.owner_id,
            request.orientation,
            finish_current=request.finish_current,
            now=self.now(),
            time_zone=self.time_zone,
        )

    def swap(self, request: SwapLiftInput) -> dict[str, Any]:
        """Trade one unrecorded lift of this account's current workout for another."""
        self.context(None, WorkoutScope.WRITE)
        return swap_lift(
            self.service,
            self.owner_id,
            request.workout_id,
            request.prescription_id,
            request.expected_exercise_id,
            request.exercise,
        )

    def prefer(self, request: PreferenceInput) -> dict[str, Any]:
        """Mark one exercise for this account alone, or clear its mark."""
        self.context(None, WorkoutScope.WRITE)
        preference = None if request.preference == "none" else Preference(request.preference)
        return set_preference(self.service, self.owner_id, request.exercise, preference)

    def log_unplanned(self, request: UnplannedWorkoutInput) -> RecordedResponse:
        """Record a workout that Iron didn't plan. A retry with its key changes nothing."""
        self.context(None, WorkoutScope.WRITE)
        return record_unplanned_workout_with_replay(
            self.service,
            self.owner_id,
            request.to_workout(),
            request.idempotency_key,
            uuid4(),
            time_zone=self.time_zone,
            now=self.now(),
            repeat_confirmed=request.repeat_confirmed,
        )

    def import_history(self, request: ImportHistoryInput) -> dict[str, Any]:
        """Write one earlier workout for this account. A rerun returns the first write."""
        self.context(None, WorkoutScope.WRITE)
        with self.service.database.connect() as connection:
            return import_history_workout(
                connection,
                self.owner_id,
                request.to_workout(),
                request.source,
                time_zone=self.time_zone,
                now=self.now(),
            )

    def set_equipment(self, request: EquipmentSetupInput) -> dict[str, Any]:
        """Give this account's exercises one list of loads that their next weights step through."""
        self.context(None, WorkoutScope.WRITE)
        return self.service.set_exercise_equipment(
            request.name,
            request.equipment_type,
            tuple(Decimal(load) for load in request.loads),
            tuple(request.exercises),
            unit=request.unit,
            progression_direction=request.progression_direction,
            owner_id=self.owner_id,
        )

    def correct_weights(self, request: WeightCorrectionInput) -> dict[str, Any]:
        """Fix logged weights in one of this account's recorded results."""
        self.context(None, WorkoutScope.WRITE)
        return self.service.correct_performed_set_weights(self.owner_id, request.to_correction())


# What each of the page's tools reads, and the line it says beside that.
PAGE_TOOLS: dict[
    str, tuple[Callable[[AuthorizedOwner], dict[str, Any]], Callable[[dict[str, Any]], str]]
] = {
    DASHBOARD_TOOL: (AuthorizedOwner.dashboard, summary),
    SHOW_HISTORY_TOOL: (AuthorizedOwner.history, lambda _shown: LINE),
}


@dataclass(frozen=True)
class HostedAuthorizer:
    service: GymService
    decision_url: str
    service_key: str
    client: httpx.Client

    def authorize(self, authorization: str) -> AuthorizedOwner:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token or any(char.isspace() for char in token):
            raise DecisionError(401, "UNAUTHENTICATED")
        try:
            response = self.client.post(
                self.decision_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Creekmasons-Service-Key": self.service_key,
                },
            )
            if response.status_code == 401:
                raise DecisionError(401, "UNAUTHENTICATED")
            if response.status_code == 403:
                raise DecisionError(403, "ACCESS_DENIED")
            response.raise_for_status()
            account = AccountDecision.model_validate_json(response.content)
            zone = ZoneInfo(account.time_zone)
            slug = f"pilot-{account.account_id}"
            with self.service.database.connect() as connection:
                connection.execute(
                    """INSERT INTO users (slug, display_name) VALUES (?, 'Pilot account')
                       ON CONFLICT(slug) DO NOTHING""",
                    (slug,),
                )
                owner = connection.execute(
                    "SELECT id FROM users WHERE slug=? AND active=1", (slug,)
                ).fetchone()
        except (httpx.HTTPError, SQLiteError, ValidationError, ZoneInfoNotFoundError) as exc:
            raise DecisionError(503, "UNAVAILABLE") from exc
        if owner is None:
            raise DecisionError(403, "ACCESS_DENIED")
        return AuthorizedOwner(self.service, int(owner["id"]), zone, frozenset(account.scopes))


def _tool_error(code: str, **details: object) -> types.CallToolResult:
    return types.CallToolResult(
        content=[], structuredContent={"error": {"code": code, **details}}, isError=True
    )


def _log_unplanned(owner: AuthorizedOwner, arguments: dict[str, Any]) -> types.CallToolResult:
    """Record an unplanned workout, or say what the assistant has to settle first."""
    try:
        response = owner.log_unplanned(UnplannedWorkoutInput.model_validate(arguments))
    except TracerAccessDenied:
        return _tool_error("INSUFFICIENT_SCOPE")
    except ValidationError as exc:
        problem = exc.errors(include_input=False, include_url=False)[0]
        place = ".".join(map(str, problem["loc"]))
        return _tool_error("INVALID_INPUT", detail=f"{place}: {problem['msg']}")
    except UnknownExercise as exc:
        return _tool_error("UNKNOWN_EXERCISE", exercise=exc.name, known_exercises=list(exc.known))
    except PossibleDuplicate as exc:
        return _tool_error(
            "POSSIBLE_DUPLICATE",
            exercises=list(exc.exercises),
            local_date=exc.local_date.isoformat(),
        )
    except IdempotencyKeyReused:
        return _tool_error("IDEMPOTENCY_KEY_REUSED")
    except GymError as exc:
        return _tool_error("INVALID_INPUT", detail=str(exc))
    except SQLiteError:
        return _tool_error("UNAVAILABLE")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=response.body)],
        structuredContent=json.loads(response.body),
        isError=response.status >= 400,
    )


def _plan_workout(
    owner: AuthorizedOwner, name: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    """Show the two planned workouts, or line one of them up."""
    try:
        if name == LINE_UP_TOOL:
            planned = owner.line_up(LineUpInput.model_validate(arguments))
        elif arguments:
            return _tool_error("INVALID_INPUT")
        else:
            planned = owner.workout_options()
    except TracerAccessDenied:
        return _tool_error("INSUFFICIENT_SCOPE")
    except ValidationError:
        return _tool_error("INVALID_INPUT")
    except WorkoutInProgress as exc:
        return _tool_error(
            "WORKOUT_IN_PROGRESS",
            orientation=exc.orientation,
            lifts_recorded=exc.done,
            lifts=exc.total,
        )
    except NoExercises as exc:
        return _tool_error("NO_EXERCISES", orientation=exc.orientation.value)
    except SQLiteError:
        return _tool_error("UNAVAILABLE")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(planned, separators=(",", ":")))],
        structuredContent=planned,
    )


def _choose_lift(
    owner: AuthorizedOwner, name: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    """Swap a planned lift, or mark an exercise."""
    try:
        if name == SWAP_TOOL:
            changed = owner.swap(SwapLiftInput.model_validate(arguments))
        else:
            changed = owner.prefer(PreferenceInput.model_validate(arguments))
    except TracerAccessDenied:
        return _tool_error("INSUFFICIENT_SCOPE")
    except ValidationError:
        return _tool_error("INVALID_INPUT")
    except WorkoutRecordNotFound:
        return _tool_error("WORKOUT_OR_PRESCRIPTION_NOT_FOUND")
    except WorkoutStateConflict:
        return _tool_error("WORKOUT_STATE_CONFLICT")
    except UnknownExercise as exc:
        return _tool_error("UNKNOWN_EXERCISE", exercise=exc.name, known_exercises=list(exc.known))
    except NoOtherLift:
        return _tool_error("NO_OTHER_LIFT")
    except UnavailableLift as exc:
        return _tool_error("LIFT_UNAVAILABLE", detail=str(exc))
    except GymError as exc:
        return _tool_error("INVALID_INPUT", detail=str(exc))
    except SQLiteError:
        return _tool_error("UNAVAILABLE")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(changed, separators=(",", ":")))],
        structuredContent=changed,
    )


def create_hosted_app(
    authorizer: HostedAuthorizer,
    openapi: dict[str, Any],
    *,
    audience: str,
    issuer: str,
    sample_enabled: bool = False,
    history_import_enabled: bool = False,
) -> Starlette:
    resource = urlsplit(audience)
    origin = f"{resource.scheme}://{resource.netloc}"
    metadata_path = "/.well-known/oauth-protected-resource" + resource.path
    server: Server[None, Request] = Server(
        "Iron Goblin", instructions=INSTRUCTIONS, website_url=WEBSITE_URL, icons=ICONS
    )
    tools = [types.Tool.model_validate(tool) for tool in [*make_tools(openapi), TOOL, HISTORY]]
    tools.append(
        types.Tool(
            name=UNPLANNED_TOOL,
            title="Log a workout Iron didn't plan",
            description="Save a workout the person says they already did that isn't the active "
            "planned workout, such as push-ups at home or a session they made up at the gym. "
            f"For a lift in the active workout, use {RECORD_TOOL} instead. Send the whole "
            "workout in one call and use only what they told you. Don't guess a missing weight: "
            "ask. The active workout and its schedule stay as they are, and these sets count "
            "like any others when Iron plans a later weight. On UNKNOWN_EXERCISE, pick the "
            "matching name from known_exercises and send again, and ask when two could match. On "
            "POSSIBLE_DUPLICATE, nothing was saved: tell them it's already recorded.",
            inputSchema=UnplannedWorkoutInput.model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=True
            ),
        )
    )
    tools.append(
        types.Tool(
            name=OPTIONS_TOOL,
            title="See both workout options",
            description="Get the next horizontal and vertical workouts as Iron plans them, with "
            "each lift's weight, sets and reps, and which one is next in the cycle. current is "
            "the workout already lined up or under way, with the IDs that recording its lifts "
            "needs. Call this when the person asks what their workout is or what they can choose "
            "from. A null weight means Iron has no result to go by, so the person picks it. The "
            "weights don't allow for time off. Each lift still to do has the alternatives it can "
            "be swapped for, and preferences lists the exercises the person has marked.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=types.ToolAnnotations(readOnlyHint=True),
        )
    )
    tools.append(
        types.Tool(
            name=LINE_UP_TOOL,
            title="Line up a workout",
            description="Make one of the two planned workouts the current one, so it shows on the "
            "dashboard and its lifts can be recorded, today or on a later day. Call this when the "
            "person asks to line up, plan, start or switch their workout. Until a lift is "
            "recorded they can still switch to the other option, which this call also returns, "
            "and the one they don't do has no effect on later workouts. A finished workout is "
            "closed first. On WORKOUT_IN_PROGRESS nothing changed: ask whether they're done with "
            "that workout.",
            inputSchema=LineUpInput.model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=True
            ),
        )
    )
    tools.append(
        types.Tool(
            name=SWAP_TOOL,
            title="Swap a lift",
            description="Trade a lift in the current workout for another of the same kind, such as "
            "one vertical push for another. Call this when the person wants something else for a "
            f"lift, with its IDs from {OPTIONS_TOOL}. Leave exercise out for the next alternative, "
            "or name the one they asked for. It changes this workout only: to keep a lift from "
            f"coming up again, use {PREFERENCE_TOOL}. A recorded lift can't be swapped. A null "
            "weight means the person picks it.",
            inputSchema=SwapLiftInput.model_json_schema(),
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False),
        )
    )
    tools.append(
        types.Tool(
            name=PREFERENCE_TOOL,
            title="Mark an exercise",
            description="Save what the person thinks of an exercise, for this account only: "
            "preferred, less preferred or banned. Call this when they say to ban an exercise, "
            "stop or start planning it, or that they'd rather do it more or less. Banning one "
            "also swaps it out of the current workout if it isn't recorded yet, and swapped says "
            "what came in. On UNKNOWN_EXERCISE, pick the matching name from known_exercises, and "
            "ask when two could match.",
            inputSchema=PreferenceInput.model_json_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=True
            ),
        )
    )
    if sample_enabled:
        tools.append(
            types.Tool(
                name=SAMPLE_TOOL,
                title="Set up a practice workout",
                description="Prepare a disposable workout for the staging rehearsal. "
                "Use only when the tester explicitly requests synthetic data.",
                inputSchema={
                    "type": "object",
                    "properties": {"confirmed": {"type": "boolean", "const": True}},
                    "required": ["confirmed"],
                    "additionalProperties": False,
                },
                annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False),
            )
        )

    if history_import_enabled:
        tools.append(
            types.Tool(
                name=HISTORY_IMPORT_TOOL,
                title="Load an earlier workout",
                description="Add one earlier workout, exported from another Iron Goblin, to this "
                "account's history. Use only when the account holder asks to load their history. "
                "Send each workout once with the same source; a rerun returns the first result.",
                inputSchema=ImportHistoryInput.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=False, destructiveHint=False, idempotentHint=True
                ),
            )
        )
        tools.append(
            types.Tool(
                name=EQUIPMENT_TOOL,
                title="Set up equipment",
                description="Set the loads a machine, stack or bar offers and attach it to this "
                "account's exercises, so their next weights step through those loads. Use only "
                "when the account holder describes their equipment. Use decrease for assisted "
                "machines, where more weight means more help. It replaces any equipment those "
                "exercises had, and reports each exercise's last weight and whether it is a load.",
                inputSchema=EquipmentSetupInput.model_json_schema(),
                annotations=types.ToolAnnotations(
                    readOnlyHint=False, destructiveHint=False, idempotentHint=True
                ),
            )
        )
        tools.append(
            types.Tool(
                name=WEIGHT_CORRECTION_TOOL,
                title="Correct a logged weight",
                description="Fix the logged weight of sets in one of this account's recorded "
                "results, such as a typo in loaded history. Use only when the account holder "
                "asks for that correction. Take the workout, prescription and result revision "
                "from performed history; reps and unit stay as they are.",
                inputSchema=WeightCorrectionInput.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False),
            )
        )

    async def list_tools() -> list[types.Tool]:
        return tools

    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        request = server.request_context.request
        if request is None:
            return _tool_error("UNAUTHENTICATED")
        owner = cast(AuthorizedOwner, request.state.iron_owner)
        if name in PAGE_TOOLS:
            read, describe = PAGE_TOOLS[name]
            if arguments:
                return _tool_error("INVALID_INPUT")
            try:
                shown = await run_in_threadpool(read, owner)
            except TracerAccessDenied:
                return _tool_error("INSUFFICIENT_SCOPE")
            except SQLiteError:
                return _tool_error("UNAVAILABLE")
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=describe(shown))],
                structuredContent=shown,
            )
        if name == UNPLANNED_TOOL:
            return await run_in_threadpool(_log_unplanned, owner, arguments)
        if name in {OPTIONS_TOOL, LINE_UP_TOOL}:
            return await run_in_threadpool(_plan_workout, owner, name, arguments)
        if name in {SWAP_TOOL, PREFERENCE_TOOL}:
            return await run_in_threadpool(_choose_lift, owner, name, arguments)
        if name == SAMPLE_TOOL and sample_enabled:
            if arguments.keys() != {"confirmed"} or arguments["confirmed"] is not True:
                return _tool_error("CONFIRMATION_REQUIRED")
            try:
                sample = await run_in_threadpool(owner.sample)
            except TracerAccessDenied:
                return _tool_error("INSUFFICIENT_SCOPE")
            except (SQLiteError, GymError):
                return _tool_error("UNAVAILABLE")
            return types.CallToolResult(content=[], structuredContent=sample)
        if name == HISTORY_IMPORT_TOOL and history_import_enabled:
            try:
                request_input = ImportHistoryInput.model_validate(arguments)
                imported = await run_in_threadpool(owner.import_history, request_input)
            except TracerAccessDenied:
                return _tool_error("INSUFFICIENT_SCOPE")
            except ValidationError:
                return _tool_error("INVALID_INPUT")
            except HistoryImportConflict:
                return _tool_error("HISTORY_IMPORT_CONFLICT")
            except GymError as exc:
                return types.CallToolResult(
                    content=[],
                    structuredContent={"error": {"code": "INVALID_INPUT", "detail": str(exc)}},
                    isError=True,
                )
            except SQLiteError:
                return _tool_error("UNAVAILABLE")
            return types.CallToolResult(content=[], structuredContent=imported)
        if name == EQUIPMENT_TOOL and history_import_enabled:
            try:
                equipment_input = EquipmentSetupInput.model_validate(arguments)
                equipment = await run_in_threadpool(owner.set_equipment, equipment_input)
            except TracerAccessDenied:
                return _tool_error("INSUFFICIENT_SCOPE")
            except ValidationError:
                return _tool_error("INVALID_INPUT")
            except GymError as exc:
                return types.CallToolResult(
                    content=[],
                    structuredContent={"error": {"code": "INVALID_INPUT", "detail": str(exc)}},
                    isError=True,
                )
            except SQLiteError:
                return _tool_error("UNAVAILABLE")
            return types.CallToolResult(content=[], structuredContent=equipment)
        if name == WEIGHT_CORRECTION_TOOL and history_import_enabled:
            try:
                correction = WeightCorrectionInput.model_validate(arguments)
                corrected = await run_in_threadpool(owner.correct_weights, correction)
            except TracerAccessDenied:
                return _tool_error("INSUFFICIENT_SCOPE")
            except ValidationError:
                return _tool_error("INVALID_INPUT")
            except WorkoutRecordNotFound:
                return _tool_error("WORKOUT_OR_PRESCRIPTION_NOT_FOUND")
            except WorkoutStateConflict:
                return _tool_error("WORKOUT_STATE_CONFLICT")
            except GymError as exc:
                return types.CallToolResult(
                    content=[],
                    structuredContent={"error": {"code": "INVALID_INPUT", "detail": str(exc)}},
                    isError=True,
                )
            except SQLiteError:
                return _tool_error("UNAVAILABLE")
            return types.CallToolResult(content=[], structuredContent=corrected)
        http = TracerHTTP(owner)
        bridge = TracerMCP(lambda forwarded: forward_wsgi(http, forwarded), openapi)
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        try:
            result: dict[str, Any] | None = await run_in_threadpool(bridge.dispatch, message)
        except SQLiteError:
            return _tool_error("UNAVAILABLE")
        if result is None or "result" not in result:
            return _tool_error("INVALID_INPUT")
        return types.CallToolResult.model_validate(result["result"])

    def require_read() -> None:
        """Check the grant before offering the page, though it holds no account data."""
        request = server.request_context.request
        code = "UNAUTHENTICATED"
        if request is not None:
            try:
                cast(AuthorizedOwner, request.state.iron_owner).context(None, WorkoutScope.READ)
                return
            except TracerAccessDenied as exc:
                code = str(exc)
        raise McpError(types.ErrorData(code=types.INVALID_REQUEST, message=code))

    async def list_resources(_request: types.ListResourcesRequest) -> types.ServerResult:
        require_read()
        page = types.Resource(
            uri=AnyUrl(PAGE_URI), name="iron-dashboard", title="Iron dashboard", mimeType=PAGE_TYPE
        )
        return types.ServerResult(types.ListResourcesResult(resources=[page]))

    async def read_resource(request: types.ReadResourceRequest) -> types.ServerResult:
        require_read()
        if str(request.params.uri) != PAGE_URI:
            raise McpError(types.ErrorData(code=RESOURCE_NOT_FOUND, message="Resource not found"))
        page = types.TextResourceContents(
            uri=request.params.uri, mimeType=PAGE_TYPE, text=page_html(), _meta=PAGE_META
        )
        return types.ServerResult(types.ReadResourceResult(contents=[page]))

    server.list_tools()(list_tools)  # type: ignore[no-untyped-call]
    server.call_tool(validate_input=False)(call_tool)
    server.request_handlers[types.ListResourcesRequest] = list_resources
    server.request_handlers[types.ReadResourceRequest] = read_resource

    manager = StreamableHTTPSessionManager(
        app=server,
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(
            allowed_hosts=[resource.netloc], allowed_origins=[origin]
        ),
        max_request_body_size=64 * 1024,
    )

    async def transport(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive=receive)
        try:
            request.state.iron_owner = await run_in_threadpool(
                authorizer.authorize, request.headers.get("Authorization", "")
            )
        except DecisionError as exc:
            headers = (
                {"WWW-Authenticate": f'Bearer resource_metadata="{origin}{metadata_path}"'}
                if exc.status == 401
                else None
            )
            response = JSONResponse(
                {"error": {"code": str(exc)}}, status_code=exc.status, headers=headers
            )
            await response(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)

    async def metadata(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "resource": audience,
                "authorization_servers": [issuer],
                "scopes_supported": list(WorkoutScope),
                "bearer_methods_supported": ["header"],
            }
        )

    async def health(_request: Request) -> JSONResponse:
        try:
            with authorizer.service.database.connect() as connection:
                connection.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        except SQLiteError:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            yield

    # A callable instance is needed so Starlette passes the ASGI scope to transport.
    class AuthorizedTransport:
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            await transport(scope, receive, send)

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route(resource.path, AuthorizedTransport(), methods=["GET", "POST", "DELETE"]),
            Route(metadata_path, metadata),
            Route("/healthz", health),
        ],
    )


def main() -> None:
    os.umask(0o077)
    path = Path(os.environ["IRON_DATABASE_PATH"])
    issuer = os.environ["CLERK_ISSUER"]
    audience = os.environ["IRON_RESOURCE_URL"]
    origin = os.environ["CREEKMASONS_PRIVATE_ORIGIN"].rstrip("/")
    service_key = os.environ["CREEKMASONS_IRON_SERVICE_KEY"]
    resource, upstream, identity = urlsplit(audience), urlsplit(origin), urlsplit(issuer)
    if (
        not path.is_absolute()
        or resource.scheme != "https"
        or not resource.hostname
        or resource.username is not None
        or resource.path not in ("/iron-goblin", "/workshop/iron-goblin/mcp")
        or resource.query
        or resource.fragment
        or identity.scheme != "https"
        or not identity.hostname
        or identity.path
        or upstream.scheme not in ("http", "https")
        or not upstream.hostname
        or upstream.username is not None
        or upstream.path
        or upstream.query
        or upstream.fragment
        or len(service_key) < 32
    ):
        raise ValueError("Invalid private Iron staging configuration")
    openapi = json.loads(Path("contracts/iron-tracer-openapi.json").read_text())
    service = GymService(Database(path))
    with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
        authorizer = HostedAuthorizer(
            service, origin + "/api/internal/pilot/iron/authorize", service_key, client
        )
        app = create_hosted_app(
            authorizer,
            openapi,
            audience=audience,
            issuer=issuer,
            sample_enabled=os.environ.get("IRON_STAGING_SAMPLE") == "1",
            history_import_enabled=os.environ.get("IRON_HISTORY_IMPORT") == "1",
        )
        host = os.environ.get("IRON_BIND_HOST", "::")
        port = int(os.environ.get("PORT", "8080"))
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            access_log=False,
            proxy_headers=False,
        )
        server = uvicorn.Server(config)
        if host != "::":
            server.run()
            return
        # asyncio's default IPv6 socket is IPv6-only. Railway health checks can
        # arrive over IPv4 while private services reach the listener over IPv6.
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            listener.bind((host, port))
            server.run(sockets=[listener])


if __name__ == "__main__":
    main()
