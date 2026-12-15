from datetime import timedelta

import pytest
from aiohttp import ClientError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption", ["locked", "locking", "unknown", "unavailable", None]
)
async def test_interruption_invalidates_even_a_queued_timer(door, interruption):
    door.change("unlocked")
    stale = next(iter(door.timers))
    await door.advance(179)
    door.change(interruption)
    assert not door.timers
    door.change("unlocked")
    await door.advance(1)
    await stale(door.start + timedelta(minutes=3))
    door.post.assert_not_awaited()
    door.command.assert_not_awaited()
    await door.advance(179)
    door.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "door", [("unlocked", None, "light.reading_lamp")], indirect=True
)
async def test_initially_unlocked_and_retry_while_still_unlocked(door):
    door.post.side_effect = [ClientError(), None]
    await door.advance(180)
    assert door.post.await_count == 1
    door.command.assert_not_awaited()
    await door.advance(60)
    assert door.post.await_count == 2
    assert door.command.await_count == 5
    assert door.post.await_args.kwargs["channel"] == "#home"
    assert not door.timers


@pytest.mark.asyncio
async def test_relock_cancels_failed_notification_retry(door):
    door.post.side_effect = TimeoutError()
    door.change("unlocked")
    await door.advance(180)
    door.change("locked")
    await door.advance(60)
    assert door.post.await_count == 1

    door.command.assert_not_awaited()


@pytest.mark.asyncio
async def test_relock_during_slack_post_prevents_stale_light_signal(door):
    door.post.side_effect = lambda **kwargs: door.change("locked")
    door.change("unlocked")
    await door.advance(180)
    door.post.assert_awaited_once()
    door.command.assert_not_awaited()


@pytest.mark.asyncio
async def test_signal_failure_does_not_retry_delivered_alert(door):
    door.command.side_effect = [None, TimeoutError(), None, None, None]
    door.change("unlocked")
    await door.advance(180)
    await door.advance(60)
    door.post.assert_awaited_once()
    assert door.command.await_count == 5
    assert door.command.await_args.args[1] == "turn_on"


@pytest.mark.asyncio
@pytest.mark.parametrize("door", [(None, None, None)], indirect=True)
async def test_light_is_optional(door):
    door.change("unlocked")
    await door.advance(180)
    door.post.assert_awaited_once()
    door.command.assert_not_awaited()
