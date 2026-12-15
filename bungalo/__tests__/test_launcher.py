from unittest.mock import AsyncMock

import pytest

from bungalo import launcher
from bungalo.constants import Service
from bungalo.plugins.registry import WORKLOADS


@pytest.mark.asyncio
async def test_launcher_schedules_enabled_plugins_and_helpers(
    plugin_config, monkeypatch
):
    docker = AsyncMock()
    supervise = AsyncMock()
    monkeypatch.setattr(launcher.asyncio, "create_subprocess_exec", docker)
    monkeypatch.setattr(launcher, "supervise", supervise)
    await launcher.main(plugin_config)
    assert set(docker.call_args.args[2:]) == {s.container_name for s in WORKLOADS}
    scheduled = {call.args[0] for call in supervise.await_args_list}
    assert scheduled == {*WORKLOADS, "dashboard listener", "launcher status"}
    plugin_config.root.dashboard_clients.clear()
    plugin_config.nut.managed_hardware.clear()
    supervise.reset_mock()
    await launcher.main(plugin_config)
    assert {call.args[0] for call in supervise.await_args_list} == {
        Service.UPS,
        Service.WORKER,
    }
