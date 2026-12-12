# Iron Goblin

What did you lift last time, and how much did you have left in the tank? Iron
Goblin keeps the sets, reps, load, and reps in reserve together so your next
workout can start from the one you actually did. It also logs cardio and keeps
each lifter's history separate.

## Find your training history

From the repository root with uv installed:

```sh
uv sync --locked --all-extras --dev
uv run gym user list --json
```

Choose a user slug from the result, then replace `YOUR_SLUG` below. The
summary counts strength workouts with recorded sets. A scheduled session on
its own doesn't earn you a workout.

```sh
uv run gym history summary --user YOUR_SLUG --json
uv run gym workout --help
```

## How a workout becomes a record

OpenClaw can turn a description into CLI calls. The CLI applies progression
rules and writes the results to SQLite. When a session ends early, the
performed sets still count. Cardio records can contribute to daily energy
estimates alongside the user's metabolic profile.

Use `GYM_DATABASE_PATH` to choose a local database. Google Sheets sync is
optional and projects the recorded data into a spreadsheet. For connection
settings, see the [runtime configuration](gym_tracker/config.py). For work on
the tracker, see the [contributor guide](AGENTS.md).
