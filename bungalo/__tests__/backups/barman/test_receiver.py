import asyncio
import json
import os
import tarfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import SecretStr, ValidationError

from bungalo.backups.barman.receiver import (
    Receiver,
    ReceiverStatus,
    _configuration,
    _docker,
)
from bungalo.config.config import BarmanBackup, RemoteBackupConfig


def test_opt_in_config(job: BarmanBackup):
    assert not RemoteBackupConfig(sync=[]).barman
    config = _configuration(job)
    assert "private-password" not in config
    assert "slot_name = bungalo_app" in config
    assert "backup_method = postgres" in config and "streaming_archiver = on" in config
    assert "RECOVERY WINDOW OF 30 DAYS" in config
    with pytest.raises(ValidationError, match="unique"):
        RemoteBackupConfig(sync=[], barman=[job, job])


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "x; DROP"},
        {"host": "server user=admin"},
        {"user": "x\n[other]"},
        {"password": "x\n*:*:*:*:bad"},
        {"interval": "PT0S"},
        {"major": 12},
        {"database": "host=example.com"},
        {"retention_days": 0},
    ],
)
def test_invalid_config(job: BarmanBackup, bad: dict):
    with pytest.raises(ValidationError):
        BarmanBackup.model_validate(job.model_dump() | bad)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source, change",
    [
        (b"", {}),
        (b"different", {}),
        (b"123", {"kind": "logical"}),
        (b"123", {"sync": "*"}),
        (b"123", {"status": "lost", "active": True}),
        (b"123", {"major": 17}),
        (b"123", {"limit_mb": -1}),
    ],
)
async def test_no_slot_mutation_on_unsafe_source(
    job: BarmanBackup, source: bytes, change: dict, status: ReceiverStatus
):
    receiver = Receiver(job)
    with (
        patch.object(
            receiver, "_status", return_value=status.model_copy(update=change)
        ),
        patch("bungalo.backups.barman.receiver._docker", return_value=source) as docker,
        patch.object(receiver, "command") as command,
        pytest.raises(ValueError),
    ):
        await receiver.maintain()
    command.assert_not_called()
    assert all(
        "cat /catalog/source" in call.args[-1] for call in docker.await_args_list
    )


@pytest.mark.asyncio
async def test_incomplete_base_cannot_clear_gap(job: BarmanBackup):
    receiver = Receiver(job)
    catalog = json.dumps(
        {
            "primary": [
                dict(backup_id="older", end_time_timestamp="100", status="DONE"),
                dict(
                    backup_id="new", end_time_timestamp="200", status="WAITING_FOR_WALS"
                ),
            ]
        }
    ).encode()
    with (
        patch.object(receiver, "command", return_value=catalog),
        patch("bungalo.backups.barman.receiver._docker") as docker,
        pytest.raises(RuntimeError, match="No new complete"),
    ):
        await receiver.backup()
    assert all("rm" not in call.args for call in docker.await_args_list)


@pytest_asyncio.fixture
async def primary():
    name = "test" + uuid4().hex[:12]
    job = BarmanBackup(
        name=name,
        host=name,
        password=SecretStr("disposable"),
        major=16,
        sslmode="disable",
        check_user="app",
        check_sql="SELECT count(*) = 1 FROM items",
    )
    receiver = Receiver(job, network=name)
    await _docker("network", "create", "--internal", name)
    try:
        await _docker(
            "run",
            "--rm",
            "-d",
            "--name",
            name,
            "--network",
            name,
            "--user=postgres",
            "--entrypoint=sh",
            "postgres:16",
            "-ec",
            """initdb -U app -D /tmp/data
echo 'host replication bungalo_backup all scram-sha-256' >> /tmp/data/pg_hba.conf
echo 'host postgres bungalo_backup all scram-sha-256' >> /tmp/data/pg_hba.conf
exec postgres -D /tmp/data -c listen_addresses='*' -c checkpoint_timeout=30s -c checkpoint_completion_target=0.1""",
        )

        async def sql(statement: str) -> bytes:
            return await _docker(
                "exec",
                name,
                "psql",
                "-U",
                "app",
                "-d",
                "postgres",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                statement,
            )

        await _docker(
            "exec",
            name,
            "sh",
            "-ec",
            "until pg_isready -U app -d postgres; do sleep 1; done",
        )
        await sql("""CREATE ROLE bungalo_backup LOGIN REPLICATION PASSWORD 'disposable';
GRANT pg_monitor TO bungalo_backup;
GRANT EXECUTE ON FUNCTION pg_control_system(), pg_switch_wal(), pg_backup_start(text,boolean),
pg_backup_stop(boolean), pg_create_restore_point(text) TO bungalo_backup;
CREATE TABLE items (id int);
INSERT INTO items VALUES (1);""")
        yield receiver, sql
    finally:
        await _docker("rm", "-f", name)
        await _docker("network", "rm", name)
        await _docker("volume", "rm", receiver.name)


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("BUNGALO_TEST_BARMAN"), reason="requires local Docker"
)
async def test_streaming_backup(primary, tmp_path: Path):
    receiver, sql = primary
    job = receiver.job
    async with receiver.running():
        with pytest.raises(ValueError, match="max_slot_wal_keep_size"):
            await receiver.maintain()
        await sql("ALTER SYSTEM SET max_slot_wal_keep_size = '256MB'")
        await sql("SELECT pg_reload_conf()")
        await asyncio.sleep(1)
        assert (await receiver.maintain())[1]
        await asyncio.sleep(4)
        status, pending = await receiver.maintain()
        assert status.active and pending, status
        base = await receiver.backup()
        await sql("INSERT INTO items VALUES (2)")
        await receiver.command(
            "switch-wal", "--archive", "--archive-timeout", "30", "primary"
        )
        job.check_sql = "SELECT count(*) = 2 FROM items"
        archive = tmp_path / "backup.tar.gz"
        with archive.open("wb") as stream:
            await receiver.drill(base, stream)
        with tarfile.open(archive) as tar:
            assert tar.getmember("./data/PG_VERSION").size > 0
        assert not (await receiver.maintain())[1]
    await sql("ALTER SYSTEM SET max_slot_wal_keep_size = '16MB'")
    await sql("SELECT pg_reload_conf()")
    await asyncio.sleep(1)
    for _ in range(6):
        await sql("INSERT INTO items VALUES (3); SELECT pg_switch_wal()")
    await sql("CHECKPOINT")
    assert (await sql("SELECT wal_status FROM pg_replication_slots")).strip() == b"lost"
    await sql("ALTER SYSTEM SET max_slot_wal_keep_size = '256MB'")
    await sql("SELECT pg_reload_conf()")
    async with receiver.running():
        assert (await receiver.maintain())[1]
        await asyncio.sleep(4)
        assert (await receiver.maintain())[0].active
        assert (await receiver.backup()) != base
        assert not (await receiver.maintain())[1]
        assert await sql("SELECT count(*) FROM items") == b"8\n"

        # Throttle a real base backup so it cannot finish before the timeout.
        slow = asyncio.create_task(
            receiver.command(
                "backup",
                "--immediate-checkpoint",
                "--bwlimit",
                "64",
                "primary",
                timeout=8,
            )
        )
        progress = "SELECT count(*) FROM pg_stat_progress_basebackup"
        async with asyncio.timeout(7):
            while await sql(progress) != b"1\n":
                await asyncio.sleep(0.25)
        with pytest.raises(TimeoutError):
            await slow
        # The primary can still be sending buffered data when the client exits.
        async with asyncio.timeout(10):
            while await sql(progress) != b"0\n":
                await asyncio.sleep(0.25)
        await _docker(
            "exec",
            receiver.name,
            "sh",
            "-ec",
            "! grep -xs pg_basebackup /proc/[0-9]*/comm",
        )

        # Suspend archiving and leave a completed segment queued alongside an error.
        with patch.object(receiver, "command"):
            await _docker(
                "exec",
                receiver.name,
                "sh",
                "-ec",
                """
                cd /catalog/primary
                mkdir -p errors
                touch -d '10 minutes ago' streaming/000000010000000000000099.partial
            """,
            )
            status, _ = await receiver.maintain()
            assert not status.archive_stalled
            await _docker(
                "exec",
                receiver.name,
                "sh",
                "-ec",
                """
                cd /catalog/primary
                touch errors/bad.unknown
                mv streaming/000000010000000000000099.partial streaming/000000010000000000000099
            """,
            )
            status, _ = await receiver.maintain()
            assert (
                status.active and status.lag is not None and status.lag < 16 * 1024**2
            )
            assert status.archive_errors and status.archive_stalled
