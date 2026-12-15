from unittest.mock import AsyncMock, patch

import pytest

from bungalo.config import BungaloConfig
from bungalo.config.config import NutConfig
from bungalo.nut import cli
from bungalo.nut.battery import StatusSummary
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
        await cli.run_ups_monitor(config)
        assert bootstrap.await_count == int(not external)
        poll.assert_awaited_once()
        health.assert_awaited_once()


@pytest.mark.asyncio
async def test_low_battery_during_notification_outage():
    config = BungaloConfig.model_construct(nut=NutConfig(), slack=None)
    nas = ClientMachine("nas", "ups")
    manager = ClientManager([nas])
    slack = AsyncMock()
    slack.create_status.side_effect = RuntimeError("offline")

    async def readings(self):
        for source, charge in [
            ("OB", 30),
            ("OB", 19),
            ("OL", 18),
            ("OB", 17),
            ("OB", 15),
        ]:
            yield StatusSummary.model_validate(
                {"ups.status": source, "battery.charge": charge}
            )

    with (
        patch.object(cli, "check_nut_status", return_value=True),
        patch.object(cli.UPSMonitor, "poll", readings),
        patch.object(manager, "shutdown_clients", side_effect=[[nas], []]) as shutdown,
    ):
        await cli.poll_task(manager, slack, config)
        assert shutdown.await_count == 2
        assert slack.create_status.await_count == 3
