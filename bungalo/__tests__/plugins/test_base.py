import os
from contextlib import ExitStack
from dataclasses import replace

import pytest

from bungalo import ipc
from bungalo.config.config import PowerConfig, RootConfig, UpsConfig, WorkerConfig
from bungalo.constants import Service
from bungalo.plugins import ups, worker as worker_plugin
from bungalo.plugins.registry import WORKLOADS, enabled_plugins


def test_secrets_and_mounts(plugin_config):
    assert {plugin.service for plugin in enabled_plugins(plugin_config)} == {
        Service.WEB,
        Service.WORKER,
        Service.POWER,
        Service.UPS,
    }
    for role, plugin in WORKLOADS.items():
        with ExitStack() as stack:
            args = plugin.command(plugin_config, stack)
        directory = ipc.RUN / f"private-{role}"
        path = directory / "config.json"
        assert path.stat().st_mode & 0o777 == 0o400
        payload = path.read_text()
        assert "slack-app" not in payload and "unused-password" not in payload
        assert ("slack-bot" in payload) == (role in ("worker", "ups"))
        assert ("disk-password" in payload) == (role == "worker")
        assert (directory / ".bungalo/id_rsa").exists() == (role == "power")
        assert (directory / "sftp-0-key_file").exists() == (role == "worker")
        expected = {
            Service.WEB: RootConfig,
            Service.WORKER: WorkerConfig,
            Service.UPS: UpsConfig,
            Service.POWER: PowerConfig,
        }[role]
        assert plugin.model is expected
        data = expected.model_validate_json(payload)
        assert "disk-password" not in data.model_dump_json()
        assert args[args.index("--name") + 1] == role.container_name
        assert f"USER=bungalo-{role}" in args
        assert "--privileged" not in args and "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges" in args and "--read-only" in args
        assert args[args.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
        assert all("docker.sock" not in v and "/root/.bungalo" not in v for v in args)
        assert not any("/restore" in arg for arg in args)
        assert ("--device" in args) == (role == "ups")
        assert args[args.index("--network") + 1] == (
            "none" if role == "web" else "bungalo-egress"
        )
        if role == "web":
            assert all(
                v.endswith(":ro") for i, v in enumerate(args) if args[i - 1] == "-v"
            )
            assert not any("power" in v for v in args)


def test_plugin_refuses_to_serialize_full_config(plugin_config):
    for plugin in (worker_plugin.PLUGIN, ups.PLUGIN):
        unsafe = replace(plugin, configure=lambda config, container: config)
        with ExitStack() as stack, pytest.raises(TypeError, match="private config"):
            unsafe.command(plugin_config, stack)
        assert not (ipc.RUN / f"private-{plugin.service}" / "config.json").exists()
