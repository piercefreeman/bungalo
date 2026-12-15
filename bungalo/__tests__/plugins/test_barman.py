import os
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from bungalo import ipc, ready
from bungalo.backups.barman.supervisor import _Supervisor, readiness_file
from bungalo.config import BungaloConfig
from bungalo.config.config import BarmanBackup, WorkerConfig
from bungalo.constants import Service
from bungalo.plugins import barman
from bungalo.plugins.registry import WORKLOADS, enabled_plugins


@pytest.fixture
def clusters(plugin_config: BungaloConfig) -> BungaloConfig:
    for name in ("alpha", "beta"):
        plugin_config.backups.barman.append(
            BarmanBackup.model_validate(
                dict(
                    name=name,
                    host=f"{name}.example.net",
                    password="replication-secret",
                    major=16,
                    check_sql="SELECT true",
                    output="nas:unused://archive/folder" if name == "alpha" else None,
                )
            )
        )
    return plugin_config


@pytest.mark.asyncio
async def test_plugin_runs_each_receiver_on_egress(clusters):
    assert barman.PLUGIN in enabled_plugins(clusters)
    with patch.object(_Supervisor, "run", autospec=True) as start:
        await barman.PLUGIN.bind(clusters)()
    supervisors = [call.args[0] for call in start.await_args_list]
    assert {s.receiver.name for s in supervisors} == {
        "bungalo-barman-alpha",
        "bungalo-barman-beta",
    }
    assert all(
        s.supervised and s.receiver.network == "bungalo-egress" for s in supervisors
    )


def test_worker_gets_only_export_endpoint(clusters):
    for service, plugin in WORKLOADS.items():
        with ExitStack() as stack:
            command = plugin.command(clusters, stack)
        assert not any("docker.sock" in arg or "/catalog" in arg for arg in command)
        payload = (ipc.RUN / f"private-{service}" / "config.json").read_text()
        assert "replication-secret" not in payload
        assert "alpha.example.net" not in payload and "SELECT true" not in payload
        assert ("unused-password" in payload) == (service == Service.WORKER)
        if service == Service.WORKER:
            assert not WorkerConfig.model_validate_json(payload).backups.barman
    assert len(clusters.backups.barman) == 2


def test_startup_requires_every_receiver_to_stream(clusters, monkeypatch):
    clusters.root.dashboard_clients.clear()
    clusters.nut.managed_hardware.clear()
    monkeypatch.setattr(ready, "get_config", lambda: clusters)
    running = "bungalo-ups\nbungalo-worker\nbungalo-barman-alpha"
    alpha, beta = clusters.backups.barman
    with patch("subprocess.check_output") as check:
        check.return_value = running
        assert not ready.ready()
        running += "\nbungalo-barman-beta"
        check.side_effect = [running, "OL"] * 3
        readiness_file(alpha).touch()
        assert not ready.ready()
        readiness_file(beta).touch()
        assert ready.ready()
        os.utime(readiness_file(alpha), (1, 1))
        assert not ready.ready()
