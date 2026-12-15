import asyncio
import contextlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from traceback import format_exc
from typing import Awaitable, Callable, Generator, Sequence, assert_never

from pydantic import BaseModel, Field, IPvAnyAddress, ValidationError, model_validator

from bungalo.app_manager import AppManager
from bungalo.config.config import SyncPair, WorkerConfig
from bungalo.config.endpoints import B2Endpoint, EndpointBase, NASEndpoint, SFTPEndpoint
from bungalo.config.paths import B2Path, FileLocation, FilePath, NASPath, SFTPPath
from bungalo.constants import DEFAULT_RCLONE_CONFIG_FILE
from bungalo.logger import CONSOLE, LOGGER
from bungalo.slack import SlackClient, SlackMessage, notice


class RemoteBase(BaseModel):
    """
    Definition that mirrors the Rclone remote definition. Used for validating
    the remote configuration before syncing.

    """

    name: str = Field(..., pattern=r"^[A-Za-z0-9_\-]+$")
    type: str

    def to_rclone_config(self) -> list[str]:
        """Convert the remote configuration to rclone's native format."""
        lines = [f"[{self.name}]"]
        config_dict = self.model_dump(
            exclude={"name"}, mode="json", by_alias=True, exclude_none=True
        )

        for key, value in config_dict.items():
            lines.append(f"{key} = {value}")

        lines.append("")  # Empty line after section
        return lines


class SMBRemote(RemoteBase):
    type: str = "smb"
    host: IPvAnyAddress | str
    user: str
    password: str = Field(serialization_alias="pass")
    domain: str | None = None

    @model_validator(mode="after")
    def validate_host(cls, value):  # noqa: N805
        if not value.host:
            raise ValueError("SMB remote must include 'host'")
        return value


class B2Remote(RemoteBase):
    type: str = "b2"
    account: str
    key: str


class SFTPRemote(RemoteBase):
    type: str = "sftp"
    host: str
    user: str
    port: int
    key_file: str
    known_hosts_file: str


class EncryptedRemote(RemoteBase):
    type: str = "crypt"
    remote: str
    password: str
    directory_name_encryption: str = "off"


class RCloneStatus(BaseModel):
    """
    Output of rclone when run with `--use-json-log`.
    """

    class Stats(BaseModel):
        transferred_bytes: int = Field(validation_alias="bytes")
        checks: int
        deleted_dirs: int = Field(validation_alias="deletedDirs")
        deletes: int
        elapsed_time: float = Field(validation_alias="elapsedTime")
        errors: int
        eta: int | None
        fatal_error: bool = Field(validation_alias="fatalError")
        renames: int
        speed: float
        total_bytes: int = Field(validation_alias="totalBytes")
        total_checks: int = Field(validation_alias="totalChecks")
        total_transfers: int = Field(validation_alias="totalTransfers")

    level: str
    msg: str
    time: datetime
    stats: Stats | None = None


class RCloneSync:
    def __init__(
        self,
        config_path: Path,
        endpoints: dict[str, EndpointBase],
        pairs: list[SyncPair],
        slack_client: SlackClient,
        progress_interval: int = 30,
        custom_rclone_args: list[str] | None = None,
        status_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config_path = config_path
        self.endpoints = endpoints
        self.pairs = pairs
        self.slack_client = slack_client
        self.progress_interval = progress_interval
        self.custom_rclone_args = custom_rclone_args or []
        self.status_callback = status_callback

    async def write_config(self) -> None:
        config_lines = []
        for nickname, endpoint in self.endpoints.items():
            remote: RemoteBase
            match endpoint:
                case NASEndpoint():
                    remote = SMBRemote(
                        name=nickname,
                        host=endpoint.ip_address,
                        user=endpoint.username,
                        password=await self._encrypt_key(
                            endpoint.password.get_secret_value()
                        ),
                        domain=endpoint.domain,
                    )
                case B2Endpoint():
                    remote = B2Remote(
                        name=nickname,
                        account=endpoint.key_id,
                        key=endpoint.application_key.get_secret_value(),
                    )
                case SFTPEndpoint():
                    remote = SFTPRemote(
                        name=nickname,
                        host=endpoint.host,
                        user=endpoint.username,
                        port=endpoint.port,
                        key_file=endpoint.key_file,
                        known_hosts_file=endpoint.known_hosts_file,
                    )
                case EndpointBase():
                    raise ValueError(
                        f"Unsupported base endpoint type: {type(endpoint)}"
                    )
                case _:
                    assert_never(endpoint)

            if endpoint.encrypt_key:
                raw_remote = remote.name
                remote.name = f"{raw_remote}-raw"
                encrypted_remote = EncryptedRemote(
                    name=raw_remote,
                    remote=f"{remote.name}:",
                    password=await self._encrypt_key(
                        endpoint.encrypt_key.get_secret_value()
                    ),
                    # When enabled, we can't pass through our raw bucket name with the crypt->b2
                    # chained backends. It will try to create a new bucket with the encrypted
                    # name instead. We could address by specifying an encrypted remote for each
                    # separate bucket we want to target, but there's not much security risk to
                    # keeping our directory names in plaintext.
                    directory_name_encryption="false",
                )
                config_lines.extend(encrypted_remote.to_rclone_config())

            config_lines.extend(remote.to_rclone_config())

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text("".join(f"{line}\n" for line in config_lines))
        CONSOLE.print(f"rclone config written → {self.config_path}")

    async def sync_all(self) -> bool:
        encountered_error = False
        for pair in self.pairs:
            try:
                with self._pair_context(pair) as (resolved_src, resolved_dst):
                    await self._emit_status(f"Syncing {resolved_src} → {resolved_dst}")
                    route = f"{resolved_src} to {resolved_dst}"
                    core_status = await self._alert(
                        notice("Backup", "Sync started", route)
                    )
                    update_status = await self.slack_client.create_status(
                        notice("Backup", "Checking files"),
                        parent_ts=core_status,
                    )
                    await self._run_sync(
                        resolved_src, resolved_dst, update_status, *pair.exclude_args
                    )
                    await self._alert(notice("Backup", "Sync complete", route))
            except Exception as exc:
                CONSOLE.print(f"Traceback: {format_exc()}")
                await self._alert(
                    notice("Backup", "Sync failed", f"{pair.src} to {pair.dst}\n{exc}")
                )
                await self._emit_status(f"Sync failed: {exc}")
                encountered_error = True
        await self._emit_status("All sync pairs completed")
        return not encountered_error

    async def _emit_status(self, detail: str) -> None:
        if self.status_callback:
            await self.status_callback(detail)

    @contextmanager
    def _pair_context(self, pair: SyncPair) -> Generator[tuple[str, str], None, None]:
        with contextlib.ExitStack() as stack:
            resolved_src = stack.enter_context(self._location_context(pair.src))
            resolved_dst = stack.enter_context(self._location_context(pair.dst))
            yield resolved_src, resolved_dst

    @contextmanager
    def _location_context(self, location: FileLocation) -> Generator[str, None, None]:
        endpoint = self.endpoints.get(location.endpoint_nickname)

        # Handle additional processing necessary to prepare the FileLocation for transfer
        # We previously used this for SMB mounts via mount_smb, but now we just configure
        # directly in rclone.
        match location:
            case NASPath() | B2Path() | SFTPPath():
                assert endpoint
                yield f"{location.endpoint_nickname}:{location.full_path}"
            case FilePath():
                # Does not need an endpoint
                yield f"{location.full_path}"
            case _:
                assert_never(endpoint)

    async def _run_sync(
        self, src: str, dst: str, update_status: SlackMessage, *filters: str
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            "rclone",
            "sync",
            "--config",
            str(self.config_path),
            src,
            dst,
            "--stats",
            f"{self.progress_interval}s",  # emits one stats line every X seconds
            "--use-json-log",
            "--stats-log-level",
            "NOTICE",
            *self.custom_rclone_args,
            *filters,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def _pipe_reader(name: str, stream: asyncio.StreamReader) -> None:
            async for line in stream:
                raw_text = line.decode(errors="replace").rstrip()
                LOGGER.info("%s: %s", name, raw_text)
                try:
                    status = RCloneStatus.model_validate_json(raw_text)
                except ValidationError:
                    LOGGER.warning("Invalid rclone progress record on %s", name)
                    continue
                try:
                    if stats := status.stats:
                        progress = (
                            f"{stats.checks:,} checked · "
                            f"{stats.transferred_bytes / 1024**2:,.3f} MiB transferred"
                        )
                        if stats.errors:
                            progress += f" · {stats.errors:,} errors"
                    else:
                        progress = status.msg.strip()
                    await self.slack_client.update_status(
                        update_status, notice("Backup", progress)
                    )
                except Exception:
                    # Losing a notification must not leave a full pipe blocking rclone.
                    LOGGER.exception("Could not publish rclone progress")

        assert process.stdout is not None and process.stderr is not None
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_pipe_reader("STDOUT", process.stdout))
                tasks.create_task(_pipe_reader("STDERR", process.stderr))
                returncode = await process.wait()
        except BaseException:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            await process.communicate()
            raise

        if returncode:
            raise RuntimeError(f"rclone exited with code {returncode}")

    async def _alert(self, message: str) -> SlackMessage:
        CONSOLE.print(message)
        return await self.slack_client.create_status(message)

    async def _encrypt_key(self, key: str) -> str:
        """
        Use rclone to encrypt a key. This will use an rclone-internal reversable
        encryption cypher to encrypt the key, then base64 encode the result.

        This prevents "shoulder surfing" of the raw password, not actually leaking
        it to an outside observer. This central rclone cypher is baked into the executable
        so generated passwords will still be readable across docker container executions.

        All "pass", "password", "client_secret" fields need to be encrypted with this function.

        """
        process = await asyncio.create_subprocess_exec(
            "rclone",
            "obscure",
            key,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode:
            raise RuntimeError(stderr.decode() or stdout.decode())
        return stdout.decode()


def validate_endpoints(endpoints: Sequence[EndpointBase]) -> dict[str, EndpointBase]:
    """
    Since the client config allows clients to specify their own nicknames for
    endpoints, we need to validate that no two endpoints have the same nickname.

    """
    endpoints_by_nickname: dict[str, EndpointBase] = {}
    for endpoint in endpoints:
        if endpoint.nickname in endpoints_by_nickname:
            raise ValueError(
                f"Duplicate endpoint nickname detected: '{endpoint.nickname}'"
            )
        endpoints_by_nickname[endpoint.nickname] = endpoint
    return endpoints_by_nickname


async def run_remote_backup(config: WorkerConfig) -> None:
    endpoints_by_nickname = validate_endpoints(config.endpoints.get_all())
    sync_pairs = [SyncPair.model_validate(raw_pair) for raw_pair in config.backups.sync]

    app_manager = AppManager.get()
    service_name = "remote_sync"
    interval_seconds = config.backups.interval.total_seconds()

    async def update_detail(detail: str) -> None:
        await app_manager.update_service(
            service_name,
            state="running",
            detail=detail,
        )

    rclone_sync = RCloneSync(
        config_path=Path(DEFAULT_RCLONE_CONFIG_FILE).expanduser(),
        endpoints=endpoints_by_nickname,
        pairs=sync_pairs,
        slack_client=SlackClient.from_config(
            config.slack, config.backups.slack_channel
        ),
        status_callback=update_detail,
    )
    await rclone_sync.write_config()

    await app_manager.update_service(
        service_name,
        state="idle",
        detail="Waiting to start remote backups",
        next_run_at=datetime.now(timezone.utc),
    )

    while True:
        start_time = datetime.now(timezone.utc)
        await app_manager.update_service(
            service_name,
            state="running",
            detail="Preparing remote backup jobs",
            last_run_at=start_time,
        )
        try:
            success = await rclone_sync.sync_all()
            completed_at = datetime.now(timezone.utc)
            if success:
                await app_manager.update_service(
                    service_name,
                    state="idle",
                    detail="Remote backups completed successfully",
                    last_run_at=completed_at,
                    next_run_at=completed_at + config.backups.interval,
                )
            else:
                await app_manager.update_service(
                    service_name,
                    state="error",
                    detail="Remote backups completed with errors",
                    last_run_at=completed_at,
                    next_run_at=completed_at + config.backups.interval,
                )
        except Exception as exc:
            CONSOLE.print(f"Sync failed: {exc}")
            if rclone_sync.slack_client:
                await rclone_sync.slack_client.create_status(
                    notice("Backup", "Sync failed", str(exc))
                )
            completed_at = datetime.now(timezone.utc)
            await app_manager.update_service(
                service_name,
                state="error",
                detail=f"Remote backup crashed: {exc}",
                last_run_at=completed_at,
                next_run_at=completed_at + config.backups.interval,
            )
        await asyncio.sleep(interval_seconds)
