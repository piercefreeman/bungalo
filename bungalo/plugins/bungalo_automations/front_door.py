"""Alert only after one continuous five-minute unlock."""

from datetime import timedelta

from .state import StateAlert

front_door = StateAlert(
    entity_id="lock.front_door_lock",
    state="unlocked",
    duration=timedelta(minutes=5),
    message=":unlock: The front door has been unlocked for at least 5 minutes.",
)
