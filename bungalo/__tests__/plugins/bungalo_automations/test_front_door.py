import pytest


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
