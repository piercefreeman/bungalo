from unittest.mock import call

import pytest


@pytest.mark.asyncio
async def test_alert_once_per_unlock_and_ignore_attribute_changes(door):
    door.change("unlocked")
    await door.advance(179)
    door.change("unlocked")
    door.post.assert_not_awaited()
    door.command.assert_not_awaited()
    await door.advance(1)
    door.post.assert_awaited_once_with(
        channel="#doors",
        text="*Front door* · Still unlocked after 3 minutes",
    )
    assert door.command.await_args_list == [
        call("light", service, {"entity_id": "light.reading_lamp"}, blocking=True)
        for service in ("turn_on", "turn_off", "turn_on", "turn_off", "turn_on")
    ]
    assert door.sleep.await_args_list == [call(1)] * 4
    door.change("unlocked")
    await door.advance(600)
    assert door.post.await_count == 1
    assert door.command.await_count == 5
    door.change("locked")
    door.change("unlocked")
    await door.advance(180)
    assert door.post.await_count == 2
    assert door.command.await_count == 10
