from datetime import timedelta
from pathlib import Path
from typing import BinaryIO
from unittest.mock import AsyncMock, patch

import pytest

from bungalo.app_manager import AppManager, utcnow
from bungalo.backups.barman import _Supervisor, _verify, _warnings
from bungalo.backups.barman.receiver import Receiver, ReceiverStatus
from bungalo.backups.remote import RCloneSync
from bungalo.config.config import BarmanBackup, BungaloConfig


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


@pytest.mark.asyncio
async def test_export_only_after_successful_restore(job: BarmanBackup, tmp_path: Path):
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
    folder = tmp_path / "share" / "dumps" / "barman-app"

    async def local_config(sync: RCloneSync):
        sync.config_path.write_text(f"[nas]\ntype = alias\nremote = {tmp_path}\n")

    async def drill(base: str, archive: BinaryIO):
        archive.write(base.encode())
        if base == "broken":
            raise RuntimeError("bad backup")

    with (
        patch.object(RCloneSync, "write_config", local_config),
        patch.object(receiver, "drill", side_effect=drill),
    ):
        await _verify(receiver, "good", config, AsyncMock())
        with pytest.raises(RuntimeError, match="bad backup"):
            await _verify(receiver, "broken", config, AsyncMock())
    assert [path.read_bytes() for path in folder.iterdir()] == [b"good"]
