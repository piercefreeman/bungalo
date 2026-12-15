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
    await door.advance(299)
    door.change(interruption)
    assert not door.timers
    door.change("unlocked")
    await door.advance(1)
    await stale(door.start + timedelta(minutes=5))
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
