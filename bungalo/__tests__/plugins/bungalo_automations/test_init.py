import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bungalo.plugins import bungalo_automations as plugin


@pytest.mark.asyncio
async def test_invalid_door_channel_does_not_fall_back(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.aiohttp_client",
        SimpleNamespace(async_get_clientsession=Mock()),
    )
    monkeypatch.setenv("BUNGALO_SLACK_CHANNEL", "#home")
    monkeypatch.setattr(plugin, "AsyncWebClient", Mock(side_effect=AssertionError))
    settings = {"bot_token": "stub", "front_door": {"slack_channel": ""}}
    assert not await plugin.async_setup(None, {plugin.DOMAIN: settings})
