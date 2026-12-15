"""Manage a streaming-only Barman receiver per PostgreSQL cluster."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import AsyncIterator, BinaryIO, Literal
from uuid import uuid4

from pydantic import BaseModel

from bungalo.config.config import BarmanBackup
from bungalo.constants import Service
from bungalo.logger import LOGGER

IMAGE_DIR = Path(__file__).parent


class ReceiverStatus(BaseModel):
    system: str
    major: int
    standby: bool
    sync: str
    limit_mb: int
    kind: Literal["physical", "logical"] | None
    status: Literal["reserved", "extended", "unreserved", "lost"] | None
    active: bool | None
    client: str | None
    sync_state: Literal["async", "potential", "sync", "quorum"] | None
    lag: int | None
    remaining: int | None
    free: int = 0
    size: int = 0
    archive_errors: bool = False
    archive_stalled: bool = False


async def _docker(
    *args: str,
    data: bytes | None = None,
    timeout: int = 90,
    output_file: BinaryIO | None = None,
) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=asyncio.subprocess.PIPE
        if data is not None
        else asyncio.subprocess.DEVNULL,
        stdout=output_file or asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(timeout):
            output, _ = await process.communicate(data)
    except (asyncio.CancelledError, TimeoutError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode == 124:
        raise TimeoutError("Barman command timed out in the receiver")
    if process.returncode:
        # Don't include credentials, SQL, or restored data in Slack or the dashboard.
        LOGGER.error(
            "Barman docker %s exited with code %s", args[0], process.returncode
        )
        raise RuntimeError(f"docker {args[0]} exited with code {process.returncode}")
    return output or b""


def _configuration(job: BarmanBackup) -> str:
    conninfo = (
        f"host={job.host} port={job.port} user={job.user} "
        f"dbname=postgres sslmode={job.sslmode} connect_timeout=10"
    )
    return f"""[barman]
barman_user = postgres
barman_home = /catalog
barman_lock_directory = /tmp
log_file = /tmp/barman.log
path_prefix = /usr/lib/postgresql/{job.major}/bin

[primary]
conninfo = {conninfo}
streaming_conninfo = {conninfo}
backup_method = postgres
archiver = off
streaming_archiver = on
streaming_archiver_name = bungalo_{job.name}
slot_name = bungalo_{job.name}
create_slot = manual
retention_policy = RECOVERY WINDOW OF {job.retention_days} DAYS
minimum_redundancy = 2
"""


def receiver_name(job: BarmanBackup) -> str:
    """Use one stable name for a primary's container and persistent catalog."""
    return f"{Service.BARMAN.container_name}-{job.name}"


class Receiver:
    """Run Barman commands against a single persistent, private Docker volume."""

    def __init__(self, job: BarmanBackup, network: str = "bridge"):
        self.job = job
        self.network = network
        self.name = receiver_name(job)
        version = hashlib.sha256((IMAGE_DIR / "Dockerfile").read_bytes()).hexdigest()[
            :12
        ]
        self.image = f"bungalo-barman:{job.major}-{version}"
        self.slot = f"bungalo_{job.name}"

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Start the receiver with private credentials and keep the catalog on exit."""
        if not await _docker("image", "ls", "-q", self.image):
            await _docker(
                "build",
                "-q",
                "--build-arg",
                f"PG_MAJOR={self.job.major}",
                "-t",
                self.image,
                str(IMAGE_DIR),
                timeout=900,
            )
        # Docker gets EOF if Bungalo exits, so the receiver cannot outlive supervision.
        container = await asyncio.create_subprocess_exec(
            "docker",
            "run",
            "--rm",
            "--init",
            "-i",
            "--name",
            self.name,
            "--network",
            self.network,
            "--read-only",
            "--tmpfs",
            "/tmp:mode=1777,nosuid,nodev,noexec",
            "--pids-limit=256",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            f"type=volume,src={self.name},dst=/catalog",
            "--entrypoint=sh",
            self.image,
            "-ec",
            "echo ready; exec cat >/dev/null",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        assert container.stdout and container.stdin
        try:
            if await asyncio.wait_for(container.stdout.readline(), 60) != b"ready\n":
                raise RuntimeError("Could not start the Barman container")
            self.container = container
            password = (
                self.job.password.get_secret_value()
                .replace("\\", "\\\\")
                .replace(":", "\\:")
            )
            await _docker(
                "exec",
                "-i",
                self.name,
                "sh",
                "-ec",
                "umask 077; cat > /tmp/pgpass",
                data=f"*:*:*:{self.job.user}:{password}\n".encode(),
            )
            await _docker(
                "exec",
                "-i",
                self.name,
                "sh",
                "-ec",
                "umask 077; cat > /catalog/barman.conf",
                data=_configuration(self.job).encode(),
            )
            yield
        finally:
            container.stdin.close()
            try:
                await asyncio.wait_for(container.wait(), 30)
            except TimeoutError:
                container.kill()
                await container.wait()

    async def command(self, *args: str, timeout: int = 90) -> bytes:
        """Execute Barman inside this receiver."""
        try:
            return await _docker(
                "exec",
                self.name,
                "timeout",
                "--kill-after=10",
                str(timeout),
                "barman",
                "-c",
                "/catalog/barman.conf",
                *args,
                timeout=timeout + 30,
            )
        except RuntimeError as error:
            raise RuntimeError(
                f"Barman {args[2] if args[0] == '-f' else args[0]} failed. Check /tmp/barman.log in {self.name}"
            ) from error

    async def maintain(self) -> tuple[ReceiverStatus, bool]:
        """Supervise WAL receipt and persist a new-base requirement across any gap."""
        status = await self._status()
        if status.major != self.job.major or status.standby:
            raise ValueError(
                "Expected a primary of the configured PostgreSQL major version"
            )
        if status.limit_mb <= 0:
            raise ValueError(
                "Set a positive, bounded max_slot_wal_keep_size on the primary"
            )
        if (
            "*" in status.sync
            or self.slot in status.sync.lower()
            or status.sync_state in {"sync", "quorum"}
        ):
            raise ValueError(
                "Exclude the Barman receiver from synchronous_standby_names"
            )
        if status.kind not in (None, "physical") or (
            status.active and status.client != self.slot
        ):
            raise ValueError("Another client owns this replication slot")

        saved = await _docker(
            "exec",
            self.name,
            "sh",
            "-ec",
            "if test -f /catalog/source; then cat /catalog/source; fi",
        )
        if not saved:
            if status.kind:
                raise ValueError("Refusing to adopt an existing replication slot")
            await _docker(
                "exec",
                "-i",
                self.name,
                "sh",
                "-ec",
                "cat > /catalog/source",
                data=status.system.encode(),
            )
        elif saved.decode() != status.system:
            raise ValueError("PostgreSQL cluster identity changed. Use a new job name")

        if not status.kind or status.status == "lost":
            if status.active:
                raise ValueError("Cannot reset an active replication slot")
            await _docker(
                "exec", self.name, "sh", "-ec", "echo new > /catalog/needs-base"
            )
            if status.status == "lost":
                await self.command("receive-wal", "--drop-slot", "primary")
            await self.command("receive-wal", "--create-slot", "primary")
        pending = await _docker(
            "exec",
            self.name,
            "sh",
            "-ec",
            "if test -f /catalog/needs-base; then cat /catalog/needs-base; "
            "elif test -f /catalog/reseeding; then echo reset; fi",
        )
        if pending.strip() == b"new" and not status.active:
            await self.command("receive-wal", "--reset", "primary")
            await _docker(
                "exec", self.name, "sh", "-ec", "echo reset > /catalog/needs-base"
            )

        await self.command("cron")
        # Only completed segments should move to the archive on an idle primary.
        catalog = await _docker(
            "exec",
            self.name,
            "sh",
            "-ec",
            """
            cd /catalog/primary
            if test -d errors; then
                find errors -mindepth 1 -printf 'error\\n' -quit
            fi
            if test -d streaming; then
                find streaming -ignore_readdir_race -regextype posix-extended \
                    -regex 'streaming/[0-9A-F]{24}' -mmin +4 -printf 'stalled\\n' -quit
            fi
            df -B1 --output=avail,size /catalog
            """,
        )
        lines = catalog.splitlines()
        status.archive_errors = b"error" in lines
        status.archive_stalled = b"stalled" in lines
        status.free, status.size = map(int, lines[-1].split())
        return status, bool(pending)

    async def latest(self) -> tuple[str, datetime] | None:
        """Read the newest completed physical backup from the Barman catalog."""
        backups = json.loads(
            await self.command("-f", "json", "list-backups", "primary")
        )
        done = [item for item in backups.get("primary", []) if item["status"] == "DONE"]
        if not done:
            return None
        item = max(done, key=lambda row: int(row["end_time_timestamp"]))
        return item["backup_id"], datetime.fromtimestamp(
            int(item["end_time_timestamp"]), UTC
        )

    async def backup(self) -> str:
        """Only clear the gap marker after a new base and all its WAL are archived."""
        # A second gap during the backup must leave its own marker in place.
        await _docker(
            "exec",
            self.name,
            "sh",
            "-ec",
            "if test -f /catalog/needs-base; then mv /catalog/needs-base /catalog/reseeding; fi",
        )
        before = await self.latest()
        await self.command(
            "backup", "--wait", "--wait-timeout", "300", "primary", timeout=86400
        )
        after = await self.latest()
        if not after or after == before:
            raise RuntimeError("No new complete base backup with archived WAL")
        await self.command("check-backup", "primary", after[0])
        await _docker("exec", self.name, "rm", "-f", "/catalog/reseeding")
        return after[0]

    async def drill(self, backup_id: str, archive: BinaryIO | None = None) -> None:
        """Replay archived WAL and verify the recovered cluster without production access."""
        info = json.loads(
            await self.command("-f", "json", "show-backup", "primary", backup_id)
        )["primary"]
        start = info["base_backup_information"]["begin_wal"]
        end = (
            info["wal_information"]["last_available"]
            or info["base_backup_information"]["end_wal"]
        )
        await self.command(
            "check-archived-wal-range", "primary", start, end, timeout=3600
        )
        tablespaces = [
            f"--tablespace={space['name']}:/tmp/recovery/ts-{int(space['oid'])}"
            for space in info["tablespaces"]
        ]
        name = f"bungalo-drill-{uuid4().hex}"
        try:
            await _docker(
                "run",
                "--rm",
                "-i",
                "--name",
                name,
                "--network=none",
                "--pids-limit=256",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--mount",
                f"type=volume,src={self.name},dst=/catalog,readonly",
                "--entrypoint=sh",
                self.image,
                "-ec",
                _DRILL,
                "drill",
                backup_id,
                self.job.database,
                self.job.check_user,
                "export" if archive else "check",
                *tablespaces,
                data=self.job.check_sql.encode(),
                output_file=archive,
                timeout=86400,
            )
        except (asyncio.CancelledError, TimeoutError):
            await _docker("rm", "-f", name)
            raise

    async def _status(self) -> ReceiverStatus:
        job = self.job
        sql = f"""
            SELECT json_build_object(
                'system', system_identifier::text,
                'major', current_setting('server_version_num')::int / 10000,
                'standby', pg_is_in_recovery(),
                'sync', current_setting('synchronous_standby_names'),
                'limit_mb', (SELECT setting::bigint FROM pg_settings
                              WHERE name = 'max_slot_wal_keep_size'),
                'kind', slot_type, 'status', wal_status, 'active', active,
                'client', application_name, 'sync_state', sync_state,
                'lag', pg_wal_lsn_diff(pg_current_wal_lsn(), write_lsn),
                'remaining', safe_wal_size)
            FROM pg_control_system()
            LEFT JOIN pg_replication_slots ON slot_name = '{self.slot}'
            LEFT JOIN pg_stat_replication ON pid = active_pid
        """
        result = await _docker(
            "exec",
            "-e",
            f"PGSSLMODE={job.sslmode}",
            self.name,
            "psql",
            "-XwAt",
            "-h",
            job.host,
            "-p",
            str(job.port),
            "-U",
            job.user,
            "-d",
            "postgres",
            "-c",
            sql,
            timeout=30,
        )
        return ReceiverStatus.model_validate_json(result)


_DRILL = """
id=$1 db=$2 role=$3 mode=$4
shift 4
cat > /tmp/check.sql
mkdir -m 700 /tmp/recovery
cd /tmp/recovery
barman -c /catalog/barman.conf restore primary "$id" "$PWD/data" --no-get-wal --target-tli latest "$@" >&2
if [ "$mode" = export ]; then tar -czf - .; fi
echo 'local all all trust' > /tmp/drill_hba
pg_ctl -D data -l /tmp/drill.log -t 3600 -o "-p 5432 -k /tmp -c listen_addresses='' -c hba_file=/tmp/drill_hba -c archive_mode=off -c hot_standby=off -c recovery_target_action=promote" -w start >&2
until pg_isready -h /tmp -U "$role" -d "$db" -q; do
    pg_ctl -D data status >/dev/null || exit 1
    sleep 1
done
result=$(psql -h /tmp -U "$role" -XqAt -v ON_ERROR_STOP=1 --dbname="$db" -f /tmp/check.sql)
[ "$result" = t ] || { echo 'check_sql must return true' >&2; exit 1; }
"""
