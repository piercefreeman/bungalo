"""Exercise real rule registration, substituting the HA clock and Slack transport."""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest_asyncio

from bungalo.plugins import bungalo_automations as plugin
from bungalo.plugins.bungalo_automations import state

START = datetime(2026, 1, 1, tzinfo=UTC)
DOOR = "lock.front_door_lock"


@pytest_asyncio.fixture
async def door(monkeypatch, request):
    """Drive the installed rule with synthetic events and a controllable clock."""
    now = START
    current = None
    initial, override, light = getattr(
        request, "param", (None, "#doors", "light.reading_lamp")
    )
    if initial:
        current = SimpleNamespace(state=initial, last_changed=START)

    listeners = {}
    timers = {}
    post = AsyncMock()

    def watch(hass, entity_id, action):
        listeners[entity_id] = action

    def schedule(hass, action, when):
        timers[action] = when
        return lambda: timers.pop(action, None)

    def change(state):
        nonlocal current
        before = current
        changed = before.last_changed if before and before.state == state else now
        current = SimpleNamespace(state=state, last_changed=changed) if state else None
        listeners[DOOR](
            SimpleNamespace(data={"old_state": before, "new_state": current})
        )

    async def advance(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)
        for action, when in list(timers.items()):
            if when <= now:
                timers.pop(action)
                await action(now)

    monkeypatch.setitem(
        sys.modules, "homeassistant.core", SimpleNamespace(callback=lambda f: f)
    )
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.event",
        SimpleNamespace(
            async_track_state_change_event=watch,
            async_track_point_in_utc_time=schedule,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.helpers.aiohttp_client",
        SimpleNamespace(
            async_get_clientsession=Mock(),
        ),
    )
    monkeypatch.setattr(
        plugin,
        "AsyncWebClient",
        Mock(return_value=SimpleNamespace(chat_postMessage=post)),
    )
    command = AsyncMock()
    sleep = AsyncMock()
    monkeypatch.setattr(state, "asyncio", SimpleNamespace(sleep=sleep))
    fake = SimpleNamespace(
        states=SimpleNamespace(get=lambda entity: current),
        services=SimpleNamespace(async_call=command),
    )
    monkeypatch.setenv("BUNGALO_SLACK_CHANNEL", "#home")
    settings: dict[str, object] = {"bot_token": "stub"}
    options = {}
    if override:
        options["slack_channel"] = override
    if light:
        options["signal_light"] = light
    if options:
        settings["front_door"] = options
    assert await plugin.async_setup(fake, {plugin.DOMAIN: settings})
    return SimpleNamespace(
        change=change,
        advance=advance,
        post=post,
        timers=timers,
        start=START,
        command=command,
        sleep=sleep,
    )
