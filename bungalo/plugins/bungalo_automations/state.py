"""One notification per uninterrupted stay in a Home Assistant state."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from aiohttp import ClientError
from slack_sdk.errors import SlackClientError

_LOGGER = logging.getLogger(__name__)
LightService = Literal["turn_on", "turn_off"]
_SIGNAL: tuple[LightService, ...] = (
    "turn_on",
    "turn_off",
    "turn_on",
    "turn_off",
    "turn_on",
)


async def _signal_light(hass: Any, entity_id: str) -> None:
    """Send two slow pulses, finishing on without setting a brightness level."""
    for index, service in enumerate(_SIGNAL):
        if index:
            await asyncio.sleep(1)
        try:
            await hass.services.async_call(
                "light", service, {"entity_id": entity_id}, blocking=True
            )
        except Exception as error:
            # A device failure must never retry a delivered Slack alert.
            _LOGGER.warning(
                "Could not %s %s (%s)", service, entity_id, type(error).__name__
            )


@dataclass(frozen=True)
class StateAlert:
    entity_id: str
    state: str
    duration: timedelta
    message: str

    def install(
        self,
        hass: Any,
        notify: Callable[[str], Awaitable[None]],
        *,
        signal_light: str | None = None,
    ) -> None:
        """Time the current state from last_changed and watch subsequent changes.

        Leaving the target state cancels pending alerts. Retry failed posts after
        a minute only while the same uninterrupted state is still current.
        Signal the optional light once after Slack accepts the message.
        """
        # These helpers are provided by the Home Assistant container.
        from homeassistant.core import callback  # pyright: ignore[reportMissingImports]
        from homeassistant.helpers.event import (  # pyright: ignore[reportMissingImports]
            async_track_point_in_utc_time,
            async_track_state_change_event,
        )

        cancel: Callable[[], None] | None = None

        @callback
        def arm() -> None:
            nonlocal cancel
            if cancel:
                cancel()
                cancel = None
            current = hass.states.get(self.entity_id)
            if current is None or current.state != self.state:
                return
            since = current.last_changed

            def still_current() -> bool:
                latest = hass.states.get(self.entity_id)
                return (
                    latest is not None
                    and latest.state == self.state
                    and latest.last_changed == since
                )

            async def fire(now: datetime) -> None:
                nonlocal cancel
                if not still_current():
                    return
                cancel = None
                try:
                    await notify(self.message)
                except (SlackClientError, ClientError, TimeoutError) as error:
                    _LOGGER.warning(
                        "Slack alert for %s failed (%s)",
                        self.entity_id,
                        type(error).__name__,
                    )
                    if still_current():
                        cancel = async_track_point_in_utc_time(
                            hass, fire, now + timedelta(minutes=1)
                        )

                    return
                if signal_light and still_current():
                    await _signal_light(hass, signal_light)

            cancel = async_track_point_in_utc_time(hass, fire, since + self.duration)

        @callback
        def changed(event: Any) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            if old is None or new is None or old.state != new.state:
                arm()

        async_track_state_change_event(hass, self.entity_id, changed)
        arm()
