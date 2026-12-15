from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from bungalo.config.config import RemoteBackupConfig, SlackConfig
from bungalo.slack import SlackClient


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "expected"),
    [(None, "C00000001"), ("#backups", "C00000002"), ("G00000003", "G00000003")],
)
async def test_backup_thread_uses_one_destination(override, expected):
    config = SlackConfig(app_token="app", bot_token="bot", channel="C00000001")
    settings = RemoteBackupConfig(sync=[], slack_channel=override)
    client = SlackClient.from_config(config, settings.slack_channel)
    api = AsyncMock()
    client._web = api
    api.conversations_list.return_value = {
        "channels": [{"name": "backups", "id": "C00000002"}]
    }
    api.chat_postMessage.return_value = {"ts": "42.0"}
    parent = await client.create_status("Syncing")
    progress = await client.create_status("Starting", parent_ts=parent)
    await client.update_status(progress, "Done")

    assert config.channel == "C00000001"
    first, second = api.chat_postMessage.await_args_list
    assert first.kwargs["channel"] == second.kwargs["channel"] == expected
    assert second.kwargs["thread_ts"] == parent.tid
    api.chat_update.assert_awaited_once_with(
        channel=expected, ts=progress.tid, text="Done"
    )
    assert api.conversations_list.await_count == int(override == "#backups")


@pytest.mark.asyncio
async def test_missing_backup_channel_does_not_abort_or_post_to_general():
    client = SlackClient.from_config(
        SlackConfig(
            app_token="app",
            bot_token="bot",
            channel="#home",
        ),
        "#missing",
    )
    api = AsyncMock()
    client._web = api
    api.conversations_list.return_value = {"channels": []}
    status = await client.create_status("Syncing")
    assert status.command_errored
    api.chat_postMessage.assert_not_awaited()

    api.conversations_list.return_value = {
        "channels": [{"name": "missing", "id": "C00000004"}]
    }
    api.chat_postMessage.return_value = {"ts": "42.0"}
    assert not (await client.create_status("Synced")).command_errored
    assert api.chat_postMessage.await_args.kwargs["channel"] == "C00000004"


@pytest.mark.parametrize("value", ["", "#", "#wrong channel", "backups"])
def test_invalid_backup_channel(value):
    with pytest.raises(ValidationError, match="slack_channel"):
        RemoteBackupConfig(sync=[], slack_channel=value)
