"""Remind the household after a continuous three-minute unlock."""

from datetime import timedelta

from .messages import notice
from .state import StateAlert

front_door = StateAlert(
    entity_id="lock.front_door_lock",
    state="unlocked",
    duration=timedelta(minutes=3),
    message=notice("Front door", "Still unlocked after 3 minutes"),
)
