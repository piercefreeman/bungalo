import asyncio
import os
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO
from unittest.mock import AsyncMock, Mock, patch

import pytest

from bungalo import ipc
from bungalo.app_manager import AppManager, utcnow
from bungalo.backups.barman.receiver import Receiver, ReceiverStatus
from bungalo.backups.barman.supervisor import _Supervisor, _warnings
from bungalo.backups.remote import RCloneSync
from bungalo.config.config import BarmanBackup, BungaloConfig
from bungalo.constants import WORKER_RCLONE_CONFIG_FILE, Service
from bungalo.plugins import barman


def test_alert_thresholds(status: ReceiverStatus):
    status.active = True
    assert not _warnings(status)
    status.archive_stalled = status.archive_errors = True
    assert len(_warnings(status)) == 2
    status.active = False
    status.lag = 20 * 1024**2
    status.remaining = 50 * 1024**2
    status.free = 50
    assert len(_warnings(status)) == 6


@pytest.fixture
def supervisor(job: BarmanBackup):
    config = BungaloConfig.model_validate(
        dict(
            slack=dict(app_token="test", bot_token="test", channel="#backup"),
            backups=dict(sync=[], barman=[job]),
        )
    )
    with patch.object(AppManager, "get", return_value=AppManager()):
        return _Supervisor(Receiver(job), config, AsyncMock())


@pytest.mark.asyncio
async def test_failed_primary_probe_clears_readiness(
    supervisor: _Supervisor, status: ReceiverStatus, monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(ipc, "RUN", tmp_path)
    supervisor.supervised = True
    supervisor.last_restore = utcnow()
    receiver = supervisor.receiver
    receiver.container = Mock(returncode=None)
    status.active = True
    observations = []

    async def after_poll(delay: int):
        observations.append(barman.ready(supervisor.config))
        if len(observations) == 2:
            raise asyncio.CancelledError

    with (
        patch.object(
            receiver,
            "maintain",
            side_effect=[(status, False), TimeoutError("primary offline")],
        ),
        patch.object(receiver, "latest", return_value=("base", utcnow())),
        patch.object(asyncio, "sleep", side_effect=after_poll),
        pytest.raises(asyncio.CancelledError),
    ):
        await supervisor._watch()
    assert observations == [True, False]


@pytest.mark.asyncio
async def test_gap_requires_new_base_then_drill(
    supervisor: _Supervisor, status: ReceiverStatus
):
    receiver = supervisor.receiver
    supervisor.last_restore = utcnow()
    status.active = True
    with (
        patch.object(
            receiver, "maintain", side_effect=[(status, True), (status, False)]
        ),
        patch.object(
            receiver, "latest", side_effect=[("old", utcnow()), ("new", utcnow())]
        ),
        patch.object(receiver, "backup", return_value="new") as backup,
        patch.object(receiver, "drill") as drill,
    ):
        await supervisor._poll(starting=True)
        assert supervisor.work and "WAL gap" in supervisor.problems[0]
        await supervisor.work
        backup.assert_awaited_once()
        drill.assert_not_awaited()
        await supervisor._poll(starting=False)
        assert supervisor.work and not supervisor.problems
        await supervisor.work
        drill.assert_awaited_once_with("new")


@pytest.mark.asyncio
async def test_supervisor_retries_and_reports(supervisor: _Supervisor):
    receiver, manager, slack = supervisor.receiver, supervisor.manager, supervisor.slack
    await supervisor._report(["disconnected"], "retrying")
    await supervisor._report(["disconnected"], "retrying")
    await supervisor._report([], "healthy")
    assert isinstance(slack, AsyncMock) and slack.create_status.await_count == 2
    with patch.object(receiver, "backup", side_effect=RuntimeError("offline")):
        await supervisor._work(None)
    assert manager._services["barman_app_backup"].state == "error"
    assert supervisor.retry_at > utcnow() + timedelta(minutes=14)
    with patch.object(receiver, "drill") as drill:
        await supervisor._work("latest")
    drill.assert_awaited_once_with("latest")
    assert manager._services["barman_app_restore"].state == "idle"
    assert supervisor.last_restore


async def drill(base: str, archive: BinaryIO):
    archive.write(base.encode())
    if base == "broken":
        raise RuntimeError("bad backup")


@pytest.mark.asyncio
@pytest.mark.parametrize("supervised", [False, True])
async def test_export_only_after_successful_restore(
    job: BarmanBackup, tmp_path: Path, supervised: bool
):
    config = BungaloConfig.model_validate(
        {
            "slack": {"app_token": "test", "bot_token": "test", "channel": "#test"},
            "endpoints": {
                "nas": [
                    dict(
                        nickname="nas",
                        ip_address="localhost",
                        username="test",
                        password="test",
                    )
                ]
            },
            "backups": {
                "sync": [],
                "barman": [job.model_dump() | {"output": "nas:nas://share/dumps"}],
            },
        }
    )
    receiver = Receiver(config.backups.barman[0])
    supervisor = _Supervisor(receiver, config, AsyncMock(), supervised=supervised)
    folder = tmp_path / "share" / "dumps" / "barman-app"
    rclone = f"[nas]\ntype = alias\nremote = {tmp_path}\n"
    worker_config = tmp_path / "worker.conf"
    worker_config.write_text(rclone)
    execute = asyncio.create_subprocess_exec

    async def local_config(sync: RCloneSync):
        assert not supervised
        sync.config_path.write_text(rclone)

    async def export(*args: str, **kwargs):
        if not supervised:
            return await execute(*args, **kwargs)
        assert args[:6] == (
            "docker",
            "exec",
            "-i",
            "-e",
            f"RCLONE_CONFIG={WORKER_RCLONE_CONFIG_FILE}",
            Service.WORKER.container_name,
        )
        assert job.password.get_secret_value() not in " ".join(args)
        # Run the exact worker shell command against a real local rclone remote.
        return await execute(
            *args[args.index("sh") :],
            env={**os.environ, "RCLONE_CONFIG": str(worker_config)},
            **kwargs,
        )

    with (
        patch.object(RCloneSync, "write_config", local_config),
        patch.object(receiver, "drill", side_effect=drill),
        patch.object(asyncio, "create_subprocess_exec", side_effect=export) as upload,
    ):
        await supervisor._verify("good")
        with pytest.raises(RuntimeError, match="bad backup"):
            await supervisor._verify("broken")
        upload.assert_awaited_once()
    assert [path.read_bytes() for path in folder.iterdir()] == [b"good"]
