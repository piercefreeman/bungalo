from unittest.mock import AsyncMock, patch

import pytest

from bungalo.nut.client_manager import ClientMachine, ClientManager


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


@pytest.mark.asyncio
async def test_retry_only_failed_clients():
    nas, router = ClientMachine("nas", "ups"), ClientMachine("router", "ups")
    manager = ClientManager([nas, router])
    with patch.object(manager, "_run", side_effect=[True, False, True]) as run:
        pending = await manager.shutdown_clients(manager.clients)
        assert pending == [router]
        assert await manager.shutdown_clients(pending) == []
        assert [call.args[0] for call in run.await_args_list] == [nas, router, router]


@pytest.mark.asyncio
async def test_wake_only_enabled_clients():
    manager = ClientManager(
        [
            ClientMachine("router", "ups"),
            ClientMachine("nas", "ups", "00:11:22:33:44:55", True),
        ]
    )
    with patch("bungalo.nut.client_manager.asyncio.get_running_loop") as loop:
        send = AsyncMock()
        loop.return_value.sock_sendto = send
        await manager.wake_clients()
        send.assert_awaited_once()
        assert len(send.await_args_list[0].args[1]) == 102
