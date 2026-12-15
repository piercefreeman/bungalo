"""Logical PostgreSQL backups on the NAS, with restore drills from B2."""

import asyncio
import json
import os
import re
import shlex
import shutil
import socket
import tarfile
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from uuid import uuid4

from bungalo import ipc
from bungalo.app_manager import AppManager, utcnow
from bungalo.backups.remote import RCloneSync, validate_endpoints
from bungalo.config.config import PostgresBackup, WorkerConfig
from bungalo.config.endpoints import SFTPEndpoint
from bungalo.constants import Service
from bungalo.logger import LOGGER
from bungalo.slack import SlackClient, notice
from bungalo.ssh import connect_endpoint

RESTORE_DIR = ipc.RUN / "restore"
POLL = timedelta(minutes=15)
STAMP = "%Y%m%dT%H%M%S%fZ"
ARCHIVE = re.compile(r"bungalo-pg-(\d{8}T\d{12}Z)-(\d+)\.tar")


async def _run(*args: str, stdin: BinaryIO | None = None) -> bytes:
    # Dump contents and SQL errors can include sensitive data. Keep them out of Slack.
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE
        if args[:2] == ("rclone", "lsjson")
        else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(3600):
            output, _ = await proc.communicate()
    except (TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        if args[:2] == ("rclone", "lsjson") and proc.returncode == 3:
            return b"[]"  # The first mirror may not have created the directory yet.
        if args[:2] == ("docker", "run"):
            stage = {
                10: "unpacking the downloaded archive",
                11: "restoring cluster roles",
                12: "restoring the database",
                13: "running check_sql",
                14: "checking data (check_sql must return true)",
            }.get(proc.returncode, "starting the disposable PostgreSQL server")
            raise RuntimeError(f"Restore failed while {stage} (exit {proc.returncode})")
        raise RuntimeError(f"{args[0]} {args[1]} exited with code {proc.returncode}")
    return output or b""


def _pack(directory: Path) -> Path:
    database = directory / "database.dump"
    globals_sql = directory / "globals.sql"
    tablespaces = directory / "tablespaces.sql"
    with database.open("rb") as dump:
        if dump.read(5) != b"PGDMP":
            raise ValueError("Invalid PostgreSQL custom dump")
    archive = directory / "backup.tar"
    with tarfile.open(archive, "w") as tar:
        for path in (globals_sql, tablespaces, database):
            if not path.stat().st_size:
                raise ValueError(f"Empty {path.name}")
            tar.add(path, arcname=path.name)
    return archive


async def backup(job: PostgresBackup, endpoint: SFTPEndpoint, config: Path) -> str:
    """Stage a logical dump over SSH and publish the complete archive to the NAS."""
    stamp = utcnow().strftime(STAMP)
    prefix = ["docker", "exec", job.container] if job.container else []
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        async with connect_endpoint(endpoint) as connection:
            for filename, tool, options in (
                (
                    "globals.sql",
                    "pg_dumpall",
                    ["--globals-only", "--no-role-passwords", "--no-tablespaces"],
                ),
                ("tablespaces.sql", "pg_dumpall", ["--tablespaces-only"]),
                ("database.dump", "pg_dump", ["-Fc", "--dbname", job.database]),
            ):
                command = shlex.join([*prefix, tool, "-w", "-U", job.user, *options])
                result = await connection.run(
                    command, encoding=None, stdout=directory / filename, timeout=3600
                )
                if result.exit_status != 0:
                    raise RuntimeError(f"{tool} failed (exit {result.exit_status})")

        archive = await asyncio.to_thread(_pack, directory)
        size = archive.stat().st_size
        target = (
            f"{job.output.endpoint_nickname}:{job.folder}/bungalo-pg-{stamp}-{size}.tar"
        )
        await _run(
            "rclone",
            "copyto",
            "--config",
            str(config),
            "--immutable",
            str(archive),
            target,
        )
    free = shutil.disk_usage(directory.parent).free
    detail = f"Saved {size:,} bytes to NAS. {free:,} bytes free for staging."
    if free < 2 * size:
        raise RuntimeError(f"{detail} Low space for the next dump.")
    return detail


# Recreate the source bootstrap role when membership grants rely on its special privileges.
_RESTORE = r"""
cd "$(mktemp -d)"
tar -xf - globals.sql database.dump || exit 10
export PGUSER="${4:-$1}" PGHOST="$PWD"
if [ -n "$4" ]; then
    # initdb creates this role. Replay its attributes and every grant unchanged.
    awk -v role="$4" '
        $0 == "CREATE ROLE " role ";" || $0 == "CREATE ROLE \"" role "\";" { found++; next }
        { print }
        END { if (found != 1) exit 1 }
    ' globals.sql > roles.sql || exit 11
    mv roles.sql globals.sql
fi
initdb -U "$PGUSER" -D data >/dev/null
pg_ctl -D data -o "-k $PWD -c listen_addresses=''" -l server.log -w start >/dev/null
psql -X -v ON_ERROR_STOP=1 -d postgres -f globals.sql >/dev/null || exit 11
if [ "$2" != postgres ]; then createdb --template=template0 -- "$2" || exit 12; fi
pg_restore --exit-on-error --no-tablespaces --dbname="$2" database.dump || exit 12
answer=$(psql -XqAt -v ON_ERROR_STOP=1 --dbname="$2" -c "$3") || exit 13
[ "$answer" = t ] || exit 14
"""


async def restore(job: PostgresBackup, source: str, config: Path) -> None:
    """Restore from B2 using the container's default tablespace and assert check_sql."""
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "backup.tar"
        try:
            await _run(
                "rclone", "copyto", "--config", str(config), source, str(archive)
            )
        except RuntimeError as exc:
            raise RuntimeError(f"Offsite download failed. {exc}") from exc
        with archive.open("rb") as stream:
            if os.environ.get("BUNGALO_ROLE") == Service.WORKER:
                await _request_restore(job, stream)
            else:
                await _restore_archive(job, stream)


def _restore_socket(job: PostgresBackup) -> str:
    # Keep long job names within the Unix socket path limit.
    return str(RESTORE_DIR / sha256(job.name.encode()).hexdigest()[:32])


async def _request_restore(job: PostgresBackup, stream: BinaryIO) -> None:
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_UNIX) as channel:
        channel.setblocking(False)
        async with asyncio.timeout(3660):
            await loop.sock_connect(channel, _restore_socket(job))
            await loop.sock_sendfile(channel, stream)
            channel.shutdown(socket.SHUT_WR)
            result = await loop.sock_recv(channel, 256)
            if result != b"1":
                raise RuntimeError(result.decode() or "Restore service disconnected")


async def serve_restores(job: PostgresBackup) -> None:
    """Run one restore at a time. Only archive bytes come from the worker."""
    path = _restore_socket(job)
    Path(path).unlink(missing_ok=True)
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        os.chmod(path, 0o666)
        server.listen(1)
        server.setblocking(False)
        while True:
            channel, _ = await loop.sock_accept(server)
            with channel:
                channel.setblocking(True)
                try:
                    with channel.makefile("rb") as stream:
                        await _restore_archive(job, stream)
                    result = b"1"
                except RuntimeError as exc:
                    result = str(exc).encode()
                except TimeoutError:
                    result = b"Restore timed out"
                channel.setblocking(False)
                try:
                    async with asyncio.timeout(5):
                        await loop.sock_sendall(channel, result)
                except OSError:
                    pass


async def _restore_archive(job: PostgresBackup, stream: BinaryIO) -> None:
    name = f"bungalo_restore_{uuid4().hex}"
    scratch = []
    if job.restore_tmpfs_mb:
        scratch = [
            "--tmpfs",
            f"/tmp:mode=1777,nosuid,nodev,noexec,size={job.restore_tmpfs_mb}m",
        ]
    try:
        await _run(
            "docker",
            "run",
            "--rm",
            "-i",
            "--name",
            name,
            "--network=none",
            "--user=postgres",
            "--cap-drop=ALL",
            "--pids-limit=256",
            "--security-opt=no-new-privileges",
            *scratch,
            "--entrypoint=sh",
            job.restore_image,
            "-eu",
            "-c",
            _RESTORE,
            "restore",
            name,
            job.database,
            job.check_sql,
            job.restore_bootstrap_role or "",
            stdin=stream,
        )
    except (TimeoutError, asyncio.CancelledError):
        try:
            await _run("docker", "rm", "-f", name)
        except RuntimeError:
            LOGGER.warning("Could not confirm removal of %s", name)
        raise


async def latest(folder: str, config: Path) -> tuple[datetime, str] | None:
    """Find the newest size-matched dump by UTC timestamp, without testing recovery."""
    output = await _run(
        "rclone", "lsjson", "--config", str(config), "--files-only", folder
    )
    candidates = []
    for entry in json.loads(output):
        match = ARCHIVE.fullmatch(entry["Name"])
        # An in-progress or truncated transfer must never reset the freshness clock.
        if not match or entry["Size"] != int(match[2]) or entry["Size"] <= 0:
            continue
        timestamp = datetime.strptime(match[1], STAMP).replace(tzinfo=UTC)
        if timestamp <= utcnow():
            candidates.append((timestamp, entry["Name"]))
    return max(candidates, default=None)


async def _notify(slack: SlackClient, message: str) -> None:
    try:
        await slack.create_status(message)
    except Exception:
        LOGGER.exception("PostgreSQL status notification failed")


async def _backup_loop(
    job: PostgresBackup,
    endpoint: SFTPEndpoint,
    config: Path,
    slack: SlackClient,
    slots: asyncio.Semaphore,
) -> None:
    manager = AppManager.get()
    service = f"postgres_dump_{job.name}"
    while True:
        started = utcnow()
        await manager.update_service(
            service, state="running", detail="Dumping PostgreSQL"
        )
        try:
            async with slots:
                detail = await backup(job, endpoint, config)
            state = "idle"
        except Exception as exc:
            detail = f"Backup failed. {exc or type(exc).__name__}"
            state = "error"
        next_run = max(started + job.interval, utcnow())
        await manager.update_service(
            service,
            state=state,
            detail=detail,
            last_run_at=utcnow(),
            next_run_at=next_run,
        )
        status = "Failed" if state == "error" else "Saved to NAS"
        await _notify(slack, notice(f"PostgreSQL {job.name}", status, detail))
        await asyncio.sleep((next_run - utcnow()).total_seconds())


async def _monitor(
    job: PostgresBackup,
    folder: str,
    config: Path,
    slack: SlackClient,
    slots: asyncio.Semaphore,
    *,
    sync_interval: timedelta | None = None,
) -> None:
    manager = AppManager.get()
    service = f"postgres_monitor_{job.name} · {folder}"
    offsite = sync_interval is not None
    max_age = 2 * job.interval + (sync_interval or timedelta())
    first_due = utcnow() + job.interval + (sync_interval or timedelta())
    last_restore: datetime | None = None
    last_problem = None
    interval = min(POLL, job.interval, job.restore_interval)
    while True:
        problem = None
        restored = None
        try:
            async with slots:
                current = await latest(folder, config)
            if current is None:
                if utcnow() >= first_due:
                    raise RuntimeError("No complete backup found")
                detail = "Waiting for first backup"
            else:
                first_due = utcnow()
                timestamp, filename = current
                detail = f"Latest backup {timestamp:%Y-%m-%d %H:%M UTC}"
                if utcnow() - timestamp > max_age:
                    raise RuntimeError(f"Stale backup. {detail}")
                if offsite and (
                    last_restore is None
                    or utcnow() - last_restore >= job.restore_interval
                ):
                    await manager.update_service(
                        service, state="running", detail=f"Restoring {filename}"
                    )
                    async with slots:
                        started = time.monotonic()
                        await restore(job, f"{folder}/{filename}", config)
                    last_restore = utcnow()
                    restored = f"Restored {filename} and passed SQL checks in {time.monotonic() - started:.1f}s"
        except Exception as exc:
            problem = f"Backup check failed. {exc or type(exc).__name__}"
            detail = problem
        if last_restore:
            detail += f". Last successful restore {last_restore:%Y-%m-%d %H:%M UTC}"
        await manager.mark_service_run(
            service,
            state="error" if problem else "idle",
            detail=detail,
            interval_seconds=interval.total_seconds(),
        )
        if restored or last_problem != problem:
            status = "Check failed" if problem else "Check passed"
            await _notify(
                slack,
                notice(f"PostgreSQL {job.name} · {folder}", status, restored or detail),
            )
        last_problem = problem
        await asyncio.sleep(interval.total_seconds())


async def run_postgres_backups(config: WorkerConfig) -> None:
    """Run independent dump schedules and NAS and B2 monitors until cancelled."""
    if not config.backups.postgres:
        raise ValueError(
            "Add a [[backups.postgres]] job to configure PostgreSQL backups"
        )
    slack = SlackClient.from_config(config.slack, config.backups.slack_channel)
    endpoints = validate_endpoints(config.endpoints.get_all())
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "rclone.conf"
        await RCloneSync(path, endpoints, [], slack).write_config()
        # Leave room for dumps while only one disposable database uses scratch space.
        slots = asyncio.Semaphore(2)
        offsite = asyncio.Semaphore(1)
        tasks = []
        for job in config.backups.postgres:
            endpoint = endpoints[job.ssh_endpoint]
            assert isinstance(endpoint, SFTPEndpoint)
            nas = f"{job.output.endpoint_nickname}:{job.folder}"
            tasks.append(_backup_loop(job, endpoint, path, slack, slots))
            tasks.append(_monitor(job, nas, path, slack, slots))
            for folder in job.mirrors(config.backups.sync):
                tasks.append(
                    _monitor(
                        job,
                        folder,
                        path,
                        slack,
                        offsite,
                        sync_interval=config.backups.interval,
                    )
                )
        await asyncio.gather(*tasks)
