import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bungalo.plugins import bungalo_automations as plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"slack_channel": ""},
        {"signal_light": "lock.front_door_lock"},
        {"signal_light": "light.all"},
        {"signal_light": "light.lamp,light.other"},
        {"signal_light": ["light.lamp"]},
    ],
)
async def test_invalid_door_settings_never_start_the_rule(monkeypatch, options):
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.aiohttp_client",
        SimpleNamespace(async_get_clientsession=Mock()),
    )
    monkeypatch.setenv("BUNGALO_SLACK_CHANNEL", "#home")
    monkeypatch.setattr(plugin, "AsyncWebClient", Mock(side_effect=AssertionError))
    settings = {"bot_token": "stub", "front_door": options}
    assert not await plugin.async_setup(None, {plugin.DOMAIN: settings})
