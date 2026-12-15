import asyncio
import os
import shlex
import subprocess
import tarfile
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import asyncssh
import pytest
import pytest_asyncio
from pydantic import ValidationError

from bungalo.app_manager import AppManager, utcnow
from bungalo.backups import postgres
from bungalo.config import BungaloConfig
from bungalo.config.config import PostgresBackup
from bungalo.config.endpoints import SFTPEndpoint
from bungalo.constants import Service


@pytest.fixture
def job() -> PostgresBackup:
    return PostgresBackup.model_validate(
        dict(
            name="app",
            ssh_endpoint="server",
            database="my app",
            output="nas:nas://share/data/postgres",
            restore_image="postgres:16",
            check_sql="SELECT count(*) = 2 FROM items",
        )
    )


@pytest.fixture
def endpoint() -> SFTPEndpoint:
    return SFTPEndpoint(
        nickname="server",
        host="localhost",
        username="backup",
        key_file="key",
        known_hosts_file="hosts",
    )


def test_postgres_paths(job: PostgresBackup, endpoint: SFTPEndpoint):
    sync: list[dict[str, object]] = [
        dict(src="nas:nas://share", dst="b2:us://bucket-us"),
        dict(src="nas:nas://share/data", dst="b2:eu://bucket-eu/backup"),
    ]

    def parse():
        return BungaloConfig.model_validate(
            dict(
                backups=dict(sync=sync, postgres=[job]),
                endpoints=dict(
                    nas=[
                        dict(
                            nickname="nas",
                            ip_address="localhost",
                            username="test",
                            password="test",
                        )
                    ],
                    b2=[
                        dict(nickname=region, key_id="test", application_key="test")
                        for region in ("us", "eu")
                    ],
                    sftp=[endpoint],
                ),
                slack=dict(app_token="test", bot_token="test", channel="#test"),
            )
        )

    assert job.mirrors(parse().backups.sync) == [
        "us:bucket-us/data/postgres/app",
        "eu:bucket-eu/backup/postgres/app",
    ]
    for pattern in ["/data/postgres/**", "*.tar"]:
        sync[0]["exclude"] = [pattern]
        with pytest.raises(ValidationError, match="must not have exclusions"):
            parse()
    del sync[0]["exclude"]
    sync.append(dict(src="sftp:server:///data", dst="nas:nas://share/data"))
    with pytest.raises(ValidationError, match="could erase"):
        parse()
    sync[:] = [dict(src="nas:nas://share/dat", dst="b2:us://bucket-us")]
    with pytest.raises(ValidationError, match="NAS to B2"):
        parse()
    job.ssh_endpoint = "missing"
    with pytest.raises(ValidationError, match="SSH endpoint"):
        parse()


@pytest.mark.parametrize(
    "invalid",
    [
        dict(interval="PT0S"),
        dict(restore_interval="-PT1H"),
        dict(name="../other"),
        dict(container="--privileged"),
        dict(restore_bootstrap_role="two words"),
        dict(restore_tmpfs_mb=0),
        dict(database="host=somewhere"),
    ],
)
def test_invalid_job(job: PostgresBackup, invalid: dict):
    with pytest.raises(ValidationError):
        PostgresBackup.model_validate(job.model_dump() | invalid)


@pytest.mark.asyncio
async def test_failed_dump_never_published(
    job: PostgresBackup, endpoint: SFTPEndpoint, tmp_path: Path
):
    job.database = "app'; echo unsafe"
    ssh = AsyncMock()
    ssh.run.side_effect = [
        MagicMock(exit_status=0),
        MagicMock(exit_status=0),
        MagicMock(exit_status=1),
    ]
    with (
        patch.object(postgres, "connect_endpoint") as connect,
        patch.object(postgres, "_run") as run,
    ):
        connect.return_value.__aenter__.return_value = ssh
        with pytest.raises(RuntimeError, match="pg_dump failed"):
            await postgres.backup(job, endpoint, tmp_path / "rclone.conf")
        run.assert_not_called()
    assert shlex.split(ssh.run.call_args.args[0])[-1] == job.database
    assert not ssh.run.call_args.kwargs["stdout"].parent.exists()


@pytest.mark.asyncio
async def test_latest_uses_dump_time_and_ignores_partial_files(tmp_path: Path):
    folder = tmp_path / "backups"
    folder.mkdir()
    complete = "bungalo-pg-20260304T090000000000Z-4.tar"
    (folder / complete).write_bytes(b"data")
    (folder / "bungalo-pg-20260305T090000000000Z-8.tar").write_bytes(b"half")
    (folder / "other.tar").touch()
    latest = await postgres.latest(str(folder), tmp_path / "rclone.conf")
    assert latest and latest[1] == complete and latest[0].day == 4


@pytest.mark.asyncio
async def test_stale_then_fresh_mirror(job: PostgresBackup, tmp_path: Path):
    now = utcnow()
    stale = (now - timedelta(days=2), "old.tar")
    fresh = (now, "today.tar")
    slack = AsyncMock()
    manager = AppManager()
    with (
        patch.object(AppManager, "get", return_value=manager),
        patch.object(postgres, "latest", side_effect=[stale, stale, fresh, fresh]),
        patch.object(postgres, "restore") as restore,
        patch.object(
            asyncio, "sleep", side_effect=[None, None, None, asyncio.CancelledError]
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await postgres._monitor(
            job,
            "us:bucket/app",
            tmp_path,
            slack,
            asyncio.Semaphore(1),
            sync_interval=timedelta(hours=6),
        )
    restore.assert_awaited_once_with(job, "us:bucket/app/today.tar", tmp_path)
    messages = [call.args[0] for call in slack.create_status.await_args_list]
    assert sum("Stale backup" in m for m in messages) == 1
    assert any("passed SQL" in m for m in messages)
    assert manager._services["postgres_monitor_app · us:bucket/app"].state == "idle"


@pytest.mark.asyncio
async def test_vanished_nas_archive_alerts_immediately(
    job: PostgresBackup, tmp_path: Path
):
    slack = AsyncMock()
    manager = AppManager()
    with (
        patch.object(AppManager, "get", return_value=manager),
        patch.object(postgres, "latest", side_effect=[(utcnow(), "new.tar"), None]),
        patch.object(postgres, "restore") as restore,
        patch.object(asyncio, "sleep", side_effect=[None, asyncio.CancelledError]),
        pytest.raises(asyncio.CancelledError),
    ):
        await postgres._monitor(
            job, "nas:share/app", tmp_path, slack, asyncio.Semaphore(1)
        )
    restore.assert_not_called()
    assert manager._services["postgres_monitor_app · nas:share/app"].state == "error"
    assert "No complete backup" in slack.create_status.await_args.args[0]


@pytest.mark.asyncio
async def test_monitor_identity(
    job: PostgresBackup, endpoint: SFTPEndpoint, tmp_path: Path
):
    manager = AppManager()
    slack = AsyncMock()
    slots = asyncio.Semaphore(1)
    with (
        patch.object(AppManager, "get", return_value=manager),
        patch.object(postgres, "latest", side_effect=[None, RuntimeError("offline")]),
        patch.object(postgres, "backup", return_value="saved"),
        patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError),
    ):
        for folder in ("us:one/app", "us:two/app"):
            with pytest.raises(asyncio.CancelledError):
                await postgres._monitor(
                    job,
                    folder,
                    tmp_path,
                    slack,
                    slots,
                    sync_interval=timedelta(hours=6),
                )
        job.name = "app_us"
        with pytest.raises(asyncio.CancelledError):
            await postgres._backup_loop(job, endpoint, tmp_path, slack, slots)
    assert not slots.locked()
    assert {name: status.state for name, status in manager._services.items()} == {
        "postgres_monitor_app · us:one/app": "idle",
        "postgres_monitor_app · us:two/app": "error",
        "postgres_dump_app_us": "idle",
    }


@pytest.mark.asyncio
async def test_shared_staging_limit(
    job: PostgresBackup, endpoint: SFTPEndpoint, tmp_path: Path
):
    slots = asyncio.Semaphore(2)
    offsite = asyncio.Semaphore(1)
    slack = AsyncMock()
    active = peak = 0
    pause = asyncio.sleep

    async def stage(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await pause(0)
        active -= 1
        return "saved"

    async with asyncio.timeout(5):
        with (
            patch.object(AppManager, "get", return_value=AppManager()),
            patch.object(postgres, "backup", side_effect=stage) as dump,
            patch.object(postgres, "restore", side_effect=stage) as restore,
            patch.object(postgres, "latest", return_value=(utcnow(), "fresh.tar")),
            patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError),
        ):
            tasks = []
            for i in range(12):
                db = job.model_copy(update={"name": f"db{i}"})
                tasks.append(
                    postgres._backup_loop(db, endpoint, tmp_path, slack, slots)
                )
                for mirror in ("us", "eu"):
                    tasks.append(
                        postgres._monitor(
                            db,
                            mirror,
                            tmp_path,
                            slack,
                            offsite,
                            sync_interval=timedelta(hours=6),
                        )
                    )
            results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert (dump.await_count, restore.await_count) == (12, 24)
    assert 1 < peak <= 3
    assert not slots.locked()
    assert not offsite.locked()


@pytest_asyncio.fixture
async def restore_service(job: PostgresBackup, monkeypatch):
    with TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setattr(postgres, "RESTORE_DIR", Path(tmp))
        task = asyncio.create_task(postgres.serve_restores(job))
        try:
            await asyncio.sleep(0)
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_worker_can_only_supply_archive(
    job: PostgresBackup, restore_service, tmp_path: Path, monkeypatch
):
    worker = job.model_copy(
        update={"restore_image": "other", "check_sql": "SELECT false"}
    )
    archive = tmp_path / "backup.tar"
    archive.write_bytes(b"data" * 100000)
    monkeypatch.setenv("BUNGALO_ROLE", Service.WORKER.value)

    async def check(trusted, stream):
        assert trusted == job
        assert await asyncio.to_thread(stream.read) == archive.read_bytes()

    with patch.object(postgres, "_restore_archive", side_effect=check) as run:
        await postgres.restore(worker, str(archive), tmp_path / "rclone.conf")
        run.assert_awaited_once()
        worker.name = "unconfigured"
        with pytest.raises(FileNotFoundError):
            await postgres.restore(worker, str(archive), tmp_path / "rclone.conf")
        run.assert_awaited_once()


def _docker(*args: str):
    subprocess.run(["docker", *args], check=True, timeout=60)


@pytest.mark.asyncio
@pytest.mark.parametrize("tablespace", [False, True])
@pytest.mark.skipif(
    not os.getenv("BUNGALO_TEST_POSTGRES"), reason="requires local Docker"
)
async def test_real_restore(
    job: PostgresBackup,
    endpoint: SFTPEndpoint,
    tmp_path: Path,
    tablespace: bool,
    monkeypatch,
    restore_service,
):
    """Regression guard for bootstrap membership grants failing on a fresh cluster."""
    conf = tmp_path / "rclone.conf"
    conf.write_text(
        f"[nas]\ntype = alias\nremote = {tmp_path}/nas\n"
        f"[offsite]\ntype = crypt\nremote = {tmp_path}/mirror\n"
        f"password = {subprocess.check_output(['rclone', 'obscure', 'test'], text=True).strip()}\n"
    )
    name = f"bungalo_test_{uuid4().hex}"
    job.container = name
    if tablespace:
        job.user = "user"  # pg_dumpall must quote this keyword.
        job.restore_bootstrap_role = job.user
        job.restore_tmpfs_mb = 256

    async def execute(process: asyncssh.SSHServerProcess):
        args = shlex.split(process.command or "")
        assert args[:3] == ["docker", "exec", name]
        assert args[3] in {"pg_dumpall", "pg_dump"}
        result = subprocess.run(args, stdout=subprocess.PIPE, timeout=60)
        process.stdout.write(result.stdout)
        process.exit(result.returncode)

    _docker(
        "run",
        "--rm",
        "-d",
        "--name",
        name,
        "--network=none",
        "--user=postgres",
        "--entrypoint=sh",
        job.restore_image,
        "-ec",
        'initdb -U "$1" -D /tmp/data && exec postgres -D /tmp/data',
        "source",
        job.user,
    )
    try:
        _docker(
            "exec",
            name,
            "sh",
            "-ec",
            'until pg_isready -U "$1" -d postgres; do sleep 0.2; done',
            "ready",
            job.user,
        )
        if tablespace:
            _docker("exec", name, "mkdir", "/tmp/extra")
            _docker(
                "exec",
                name,
                "psql",
                "-U",
                job.user,
                "-d",
                "postgres",
                "-c",
                "CREATE TABLESPACE extra LOCATION '/tmp/extra'",
            )
            _docker(
                "exec", name, "createdb", "-U", job.user, "-D", "extra", job.database
            )
        else:
            job.database = "postgres"
        _docker(
            "exec",
            name,
            "psql",
            "-U",
            job.user,
            "-d",
            job.database,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "CREATE ROLE owner1; CREATE TABLE items(i integer); "
            "INSERT INTO items VALUES (1),(2); ALTER TABLE items OWNER TO owner1;",
        )
        if tablespace:
            _docker(
                "exec",
                name,
                "psql",
                "-U",
                job.user,
                "-d",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE ROLE reader; GRANT owner1 TO reader WITH INHERIT FALSE;",
            )
            job.check_sql = (
                "SELECT (SELECT count(*) = 2 FROM items) AND EXISTS ("
                "SELECT 1 FROM pg_auth_members WHERE roleid = 'owner1'::regrole "
                "AND member = 'reader'::regrole AND grantor = 10 "
                "AND NOT admin_option AND NOT inherit_option AND set_option)"
            )
        host = asyncssh.generate_private_key("ssh-ed25519")
        key = asyncssh.generate_private_key("ssh-ed25519")
        authorized = tmp_path / "authorized_keys"
        authorized.write_bytes(key.export_public_key())
        endpoint.host = "127.0.0.1"
        endpoint.key_file = str(tmp_path / "id")
        endpoint.known_hosts_file = str(tmp_path / "hosts")
        key.write_private_key(endpoint.key_file)
        async with await asyncssh.create_server(
            asyncssh.SSHServer,
            endpoint.host,
            0,
            kex_algs=["mlkem768x25519-sha256"],
            server_host_keys=[host],
            authorized_client_keys=str(authorized),
            process_factory=execute,
            encoding=None,
        ) as server:
            endpoint.port = server.get_port()
            Path(endpoint.known_hosts_file).write_text(
                f"[127.0.0.1]:{endpoint.port} {host.export_public_key().decode()}"
            )
            await postgres.backup(job, endpoint, conf)
    finally:
        _docker("rm", "-f", name)
    with tarfile.open(next((tmp_path / "nas").rglob("*.tar"))) as tar:
        definitions = tar.extractfile("tablespaces.sql")
        assert definitions is not None
        assert (b"CREATE TABLESPACE extra" in definitions.read()) == tablespace
    await postgres._run(
        "rclone", "sync", "--config", str(conf), "nas:share", "offsite:backup"
    )
    folder = "offsite:backup/data/postgres/app"
    current = await postgres.latest(folder, conf)
    assert current
    source = f"{folder}/{current[1]}"
    if tablespace:
        other = job.model_copy(update={"restore_bootstrap_role": None})
        with pytest.raises(RuntimeError, match="restoring cluster roles"):
            await postgres.restore(other, source, conf)
        monkeypatch.setenv("BUNGALO_ROLE", Service.WORKER.value)
    await postgres.restore(job, source, conf)
    job.check_sql = "SELECT count(*) = 3 FROM items"
    with pytest.raises(RuntimeError, match="check_sql must return true"):
        await postgres.restore(job, source, conf)
