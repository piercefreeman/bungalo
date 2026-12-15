"""Python automations loaded by Home Assistant from custom_components."""

import logging
import os
import re
from functools import partial
from typing import Any

from slack_sdk.web.async_client import AsyncWebClient

from .front_door import front_door

DOMAIN = "bungalo_automations"
ALERTS = {"front_door": front_door}
_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: Any, config: dict[str, Any]) -> bool:
    """Validate every destination before registering any state listeners."""
    from homeassistant.helpers.aiohttp_client import (  # pyright: ignore[reportMissingImports]
        async_get_clientsession,
    )

    settings = config[DOMAIN]
    if not isinstance(settings, dict) or settings.keys() - {"bot_token", *ALERTS}:
        _LOGGER.error("Invalid configuration for %s", DOMAIN)
        return False
    token = settings.get("bot_token")
    if not isinstance(token, str) or not token.strip():
        _LOGGER.error("Configure bot_token for %s", DOMAIN)
        return False

    default = os.environ.get("BUNGALO_SLACK_CHANNEL")
    destinations = {}
    for name in ALERTS:
        options = settings.get(name, {})
        if not isinstance(options, dict) or options.keys() - {
            "slack_channel",
            "signal_light",
        }:
            _LOGGER.error("Invalid configuration for %s.%s", DOMAIN, name)
            return False
        channel = options.get("slack_channel", default)
        if not isinstance(channel, str) or not re.fullmatch(
            r"#[^#\s]+|[CGD][A-Za-z0-9]{8,}", channel
        ):
            _LOGGER.error("Invalid or missing slack_channel for %s", name)
            return False
        light = options.get("signal_light")
        if light is not None and (
            not isinstance(light, str)
            or not re.fullmatch(r"light\.[a-z0-9_]+", light)
            or light == "light.all"
        ):
            _LOGGER.error("Invalid signal_light for %s", name)
            return False
        destinations[name] = channel, light

    client = AsyncWebClient(token=token, session=async_get_clientsession(hass))

    async def notify(channel: str, message: str) -> None:
        await client.chat_postMessage(channel=channel, text=message)

    for name, alert in ALERTS.items():
        channel, light = destinations[name]
        alert.install(hass, partial(notify, channel), signal_light=light)
        _LOGGER.info("Watching %s for %s", alert.entity_id, alert.state)
    return True
