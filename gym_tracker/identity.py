"""How this server introduces itself in the MCP handshake.

Claude reads the icon only as an inline PNG or JPEG of 64 to 128 px under 10 KB,
and drops serverInfo past about 16,000 characters, so the PNG is written out
here instead of linked. The drawing it comes from is public/goblins/iron.svg
in Geoffe-Ga/creekmasons-auth.
"""

from mcp.types import Icon

WEBSITE_URL = "https://geoffe-gallinger.com/workshop/iron-goblin/"
INSTRUCTIONS = (
    "Iron Goblin holds the signed-in account's strength training: the active workout with its "
    "prescribed exercises, and the history of what was performed. Before recording a lift, read "
    "the workout with iron_goblin_get_workout_options: it names the lifts and carries the IDs "
    "that recording needs, and it plans the next horizontal and vertical workouts. "
    "iron_goblin_line_up_workout makes one of the two the active workout. "
    "iron_goblin_swap_lift trades a planned lift for another, and "
    "iron_goblin_set_exercise_preference marks an exercise as preferred, less preferred or "
    "banned for this account. "
    "Save a workout Iron didn't plan with iron_goblin_log_unplanned_workout. "
    "iron_goblin_show_dashboard draws the current workout as a card."
)
_PNG = (
    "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"
)
ICONS = [Icon(src=f"data:image/png;base64,{_PNG}", mimeType="image/png", sizes=["128x128"])]
