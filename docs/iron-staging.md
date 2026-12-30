# Iron Goblin staging

The hosted MCP adapter resolves the verified Creekmasons account on every request
and uses its own Iron owner, exact tool scope and time zone. It reuses the
canonical workout tracer for recording, idempotent replay and performed history.
Sheets is outside the deployed process.

## Railway configuration

Attach a fresh persistent volume to the private `iron` service. Run one replica.
Set `IRON_DATABASE_PATH=/data/iron.sqlite3`, `PORT=8080`, `CLERK_ISSUER` to the
Development issuer and `IRON_RESOURCE_URL` to the exact staging HTTPS endpoint
ending in `/iron-goblin`. Set `CREEKMASONS_PRIVATE_ORIGIN` to the auth service's
private origin and reference only `CREEKMASONS_IRON_SERVICE_KEY` from that service.
Set the auth service's corresponding Iron resource, approved client ID and
operator as documented in Creekmasons Auth.

The shared ingress keeps `IRON_ENABLED=0` while services start. With the
operator's approval, enable it only for a reachable synthetic trial once the
Clerk resource, client and opaque token are verified. Keep Macro's flag and
storage independent. Configure the product scopes `workouts:read` and
`workouts:write` and approve that client only.

## Synthetic trial

Set `IRON_STAGING_SAMPLE=1` on the staging Iron service to make the sample
workout tool available. The tool requires write permission and explicit
confirmation. It creates sample equipment and an exercise only in the
authorized owner's private catalog. Use a fresh trial account.

1. Redeem an Iron invite and confirm your time zone in Creekmasons Auth.
2. Connect from the isolated OpenClaw profile and authorize the Iron resource.
3. Ask to prepare a synthetic workout, confirm it, and read the prescription.
   Log three sample sets with a final-set RIR and retry using the same key.
   Confirm one result and one audit event.
4. From a second invited account, check empty performed history and attempt
   the same record ID. Confirm it gives the public missing-record response.
5. Revoke the first user's Iron invite and check that reads, writes and replays
   fail. A separately granted Macro account can continue to use Macro.

Run `uv run pytest -q --no-cov tests/test_hosted.py` to exercise the hosted
transport with synthetic authorization. Full equipment onboarding, prior
workouts, self-service edits, hosted recovery and all four real connector
results are still required for release.

## Lining up a planned workout

Two tools are always available. `iron_goblin_get_workout_options` needs read
permission and returns the next horizontal and vertical workouts as the planner
picks them, which one is next in the cycle, and the current workout with the
names, weights and IDs that recording needs. `iron_goblin_line_up_workout` needs
write permission and makes one of the two the active workout, which the dashboard
shows. An account still has one active workout at a time.

- **The option not done:** it's planned on request and never stored. Until a lift
  is recorded, lining up the other orientation replaces the workout, so only a
  workout that was started moves the cycle.
- **A later day:** the workout waits until its lifts are recorded, and each result
  keeps the day it was performed. The first result also resets the workout's start
  time, so later weights treat it as newer than anything done while it waited. The
  weights are the ones planned when it was lined up.
- **After a workout:** lining up the next one closes a finished workout as
  `completed`. One with lifts still to do fails with `WORKOUT_IN_PROGRESS`, and
  `finish_current` closes it as `partial`.
- **Same day:** an account has one scheduled workout a day, so the next one gets
  the first free day. That date is only a label.
- **Time off:** the planner steps from each lift's latest result, however old.

## Swapping a lift and marking exercises

`iron_goblin_swap_lift` and `iron_goblin_set_exercise_preference` are always
available and need write permission. The card uses both: a tap on a lift swaps it.

- **A place in a workout:** a lift can be swapped for another of the same category
  and orientation, until it's recorded. Without a name, the next one comes up, and
  repeated swaps go round them all. The order is the account's own lifts, then a
  short built-in list, then the less preferred ones.
- **The built-in list:** it's in `gym_tracker/lift_choices.py`. A lift from it joins
  the account when someone swaps it in, with `active=0`, so Iron doesn't plan it
  until it has been recorded or marked as preferred. One also steps in when every
  lift the account had for a place is banned.
- **Preferences:** `exercise_preferences` holds one mark per account and exercise:
  `preferred`, `less_preferred` or `banned`. No row means neither. Iron plans
  preferred lifts first and less preferred ones only when nothing else fits. It
  never plans or offers a banned one. A mark never affects another account, also on
  an exercise that they share.
- **A ban during a workout:** it swaps the lift out of the current workout as well,
  unless it's recorded or nothing else fits.
- **Two names for one lift:** names listed together in `SAME_MOVEMENT`, such as
  reverse-grip and underhand-grip pulldowns, count as one lift. They share a mark
  and the last weight, and each result keeps the name it was logged under.

## Workouts Iron didn't plan

`iron_goblin_log_unplanned_workout` is always available and needs write
permission. It saves one finished workout, such as push-ups at home, with 1 to
20 exercises and 1 to 20 sets each. The day defaults to today in the account's
time zone, and an earlier day can be given.

- **Names:** "push ups", "pushups" and "Push-Up" are the same exercise, and so
  are "air squats" and "Bodyweight Squat". Any other name fails with
  `UNKNOWN_EXERCISE` and the account's exercise names, for the assistant to pick
  from. `new_exercise` adds one that isn't there, and Iron can plan it later.
- **Weights:** a set with no weight counts as bodyweight, but only for a
  bodyweight exercise. Any weight is accepted, even one the exercise's equipment
  lacks, because it was lifted somewhere.
- **Retries:** the same key returns the first answer. A new key with sets already
  recorded for that exercise and day fails with `POSSIBLE_DUPLICATE` and saves
  nothing, unless `repeat_confirmed` is true.
- **The plan:** the workout is stored as `manual`, `mixed` and `completed`. The
  active workout, its prescriptions and the horizontal and vertical cycle don't
  change. The sets count as the exercise's latest result when a later workout is
  planned, as logged and loaded ones do.

## Loading earlier workouts

An account holder can bring workouts exported from another Iron Goblin store
into their hosted history. Set `IRON_HISTORY_IMPORT=1` on the Iron service to
make `iron_goblin_import_history_workout` available. The tool needs write
permission and writes only to the signed-in account. It takes one workout per
call, with the export's workout ID and a short source label such as
`openclaw-history`. A rerun with the same values returns the first result and
writes nothing. A rerun with changed values fails with
`HISTORY_IMPORT_CONFLICT`, so a correction goes through the normal edit path.

1. Take a backup of the Iron volume before the first load.
2. Set the flag, which redeploys the newest commit on the service's branch.
3. Rehearse locally first with the CLI against a scratch database:
   `gym history import export.csv --catalog catalog.json --user geoff
   --source openclaw-history`. It is a dry run unless `--apply` is given. The
   catalog maps each exercise name to its category, orientation and
   equipment type, because the export does not carry them.
4. Send each workout through the tool, then read the performed history month
   by month and compare workout and set counts with the export.
5. Remove the flag when the load is complete.

Imported exercises have no equipment attached, so their next prescription
repeats the last working weight until equipment is set up. The same flag also
makes `iron_goblin_set_exercise_equipment` available. It takes the loads a
stack, bar or machine offers, a progression direction (`decrease` for assisted
machines, where more weight means more help) and the account's exercises that
use it. It replaces any equipment those exercises had, so a rerun with
corrected loads is safe. The answer names each exercise's last recorded weight
and whether that weight is one of the loads. Iron refuses a result logged at a
weight the equipment lacks, so settle any weight that is not a load with the
account holder before their next workout. Set up equipment after the workouts
that use it are loaded, because the exercises must already be the account's.

The flag also makes `iron_goblin_correct_set_weights` available, for fixing a
typo in a logged weight. It takes one result's workout and prescription IDs
and its result revision, all from performed history, plus the set numbers and
their corrected weights. Reps and unit stay as they are. A stale revision
fails with `WORKOUT_STATE_CONFLICT`, and a weight the exercise's required
equipment lacks is refused, as it is when a result is recorded.

The ledger keeps
each source workout's progression flag for support review; current
progression rules do not read it.

[Shared Railway stage](https://github.com/rubotpaul-assistant/iron-goblin/issues/17) ·
[Iron staging acceptance](https://github.com/rubotpaul-assistant/iron-goblin/issues/24)

The workshop deployment uses
`https://geoffe-gallinger.com/workshop/iron-goblin/mcp` for both
`IRON_RESOURCE_URL` and the account service's `PILOT_IRON_RESOURCE_URL`.
