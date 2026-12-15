from contextlib import ExitStack
from pathlib import Path

import pytest

from bungalo.constants import Service
from bungalo.plugins import ups, worker as worker_plugin
from bungalo.plugins.registry import enabled_plugins


def test_external_nut_without_power_or_web(plugin_config):
    plugin_config.nut.external = True
    plugin_config.nut.managed_hardware.clear()
    plugin_config.root.dashboard_clients.clear()
    assert [p.service for p in enabled_plugins(plugin_config)] == [
        Service.UPS,
        Service.WORKER,
    ]
    with ExitStack() as stack:
        args = ups.PLUGIN.command(plugin_config, stack)
        assert args[args.index("--network") + 1] == "host"
        assert "--device" not in args
        assert not any("/power" in arg for arg in args)
        assert not any(
            "BUNGALO_DASHBOARD_URL" in arg
            for arg in worker_plugin.PLUGIN.command(plugin_config, stack)
        )


def test_ups_matches_only_one_device(tmp_path):
    for i in (1, 2):
        dev = tmp_path / str(i)
        dev.mkdir()
        for k, v in dict(
            idVendor="0764", idProduct="0601", busnum="1", devnum=str(i)
        ).items():
            (dev / k).write_text(v)
        if i == 1:
            assert ups.ups_device(tmp_path) == Path("/dev/bus/usb/001/001")
    with pytest.raises(RuntimeError):
        ups.ups_device(tmp_path)
