from unittest.mock import AsyncMock, patch

import pytest

from bungalo.config import BungaloConfig
from bungalo.config.config import NutConfig
from bungalo.nut import cli
from bungalo.nut.client_manager import ClientMachine, ClientManager


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [True, False])
async def test_ups_driver_ownership(external: bool):
    config = BungaloConfig.model_construct(nut=NutConfig(external=external), slack=None)
    with (
        patch.object(cli.sys, "platform", "linux"),
        patch.object(cli.SlackClient, "from_config"),
        patch.object(cli, "bootstrap_task") as bootstrap,
        patch.object(cli, "poll_task") as poll,
        patch.object(cli, "healthcheck_task") as health,
    ):
        await cli.main(config)
        assert bootstrap.await_count == int(not external)
        poll.assert_awaited_once()
        health.assert_awaited_once()


@pytest.mark.asyncio
async def test_ups_checks_host_key_and_command_result():
    manager = ClientManager([ClientMachine("nas", "ups")])
    with patch("bungalo.ssh.asyncssh_connect", new_callable=AsyncMock) as connect:
        conn = connect.return_value
        conn.run.side_effect = PermissionError
        assert await manager.healthcheck() == {"nas:ups": False}
        assert connect.call_args.kwargs["known_hosts"].endswith("/ssh/ups-known_hosts")
        assert connect.call_args.kwargs["agent_path"] is None
        conn.run.assert_awaited_once_with(
            'echo "Connection test"', timeout=10, check=True
        )
