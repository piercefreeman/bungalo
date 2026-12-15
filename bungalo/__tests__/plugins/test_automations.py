"""Exercise real rule registration, substituting the HA clock and Slack transport."""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp import ClientError

from bungalo.plugins import bungalo_automations as plugin

START = datetime(2026, 1, 1, tzinfo=UTC)
DOOR = "lock.front_door_lock"


@pytest_asyncio.fixture
async def door(monkeypatch, request):
    now = START
    current = None
    initial, override = getattr(request, "param", (None, "#doors"))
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
    fake = SimpleNamespace(states=SimpleNamespace(get=lambda entity: current))
    monkeypatch.setenv("BUNGALO_SLACK_CHANNEL", "#home")
    settings: dict[str, object] = {"bot_token": "stub"}
    if override:
        settings["front_door"] = {"slack_channel": override}
    assert await plugin.async_setup(fake, {plugin.DOMAIN: settings})
    return SimpleNamespace(change=change, advance=advance, post=post, timers=timers)


@pytest.mark.asyncio
async def test_alert_once_per_unlock_and_ignore_attribute_changes(door):
    door.change("unlocked")
    await door.advance(299)
    door.change("unlocked")
    door.post.assert_not_awaited()
    await door.advance(1)
    door.post.assert_awaited_once_with(
        channel="#doors",
        text=":unlock: The front door has been unlocked for at least 5 minutes.",
    )
    door.change("unlocked")
    await door.advance(600)
    assert door.post.await_count == 1
    door.change("locked")
    door.change("unlocked")
    await door.advance(300)
    assert door.post.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption", ["locked", "locking", "unknown", "unavailable", None]
)
async def test_interruption_invalidates_even_a_queued_timer(door, interruption):
    door.change("unlocked")
    stale = next(iter(door.timers))
    await door.advance(299)
    door.change(interruption)
    assert not door.timers
    door.change("unlocked")
    await door.advance(1)
    await stale(START + timedelta(minutes=5))
    door.post.assert_not_awaited()
    await door.advance(299)
    door.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("door", [("unlocked", None)], indirect=True)
async def test_initially_unlocked_and_retry_while_still_unlocked(door):
    door.post.side_effect = [ClientError(), None]
    await door.advance(300)
    assert door.post.await_count == 1
    await door.advance(60)
    assert door.post.await_count == 2
    assert door.post.await_args.kwargs["channel"] == "#home"
    assert not door.timers


@pytest.mark.asyncio
async def test_relock_cancels_failed_notification_retry(door):
    door.post.side_effect = TimeoutError()
    door.change("unlocked")
    await door.advance(300)
    door.change("locked")
    await door.advance(60)
    assert door.post.await_count == 1


@pytest.mark.asyncio
async def test_invalid_door_channel_does_not_fall_back(door, monkeypatch):
    monkeypatch.setattr(plugin, "AsyncWebClient", Mock(side_effect=AssertionError))
    settings = {"bot_token": "stub", "front_door": {"slack_channel": ""}}
    assert not await plugin.async_setup(None, {plugin.DOMAIN: settings})
