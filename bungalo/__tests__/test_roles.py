import os
from contextlib import ExitStack
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from bungalo import ipc, roles
from bungalo.constants import Service
from bungalo.plugins.registry import WORKLOADS


@pytest.mark.asyncio
async def test_child_dispatch_only_runs_registered_workloads(
    plugin_config, monkeypatch
):
    run = AsyncMock()
    plugin = replace(WORKLOADS[Service.WEB], run=run)
    monkeypatch.setitem(WORKLOADS, Service.WEB, plugin)
    with ExitStack() as stack:
        plugin.command(plugin_config, stack)
    monkeypatch.setattr(roles, "PRIVATE", ipc.RUN / "private-web")
    monkeypatch.setattr(os, "getuid", lambda: 65534)
    monkeypatch.setenv("BUNGALO_ROLE", Service.WEB.value)
    await roles.main()
    run.assert_awaited_once_with(plugin_config.root)
    for name in (Service.JELLYFIN.value, "unknown"):
        monkeypatch.setenv("BUNGALO_ROLE", name)
        with pytest.raises(ValueError):
            await roles.main()
    run.assert_awaited_once()
