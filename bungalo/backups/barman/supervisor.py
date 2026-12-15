"""Schedule and monitor physical backups independently of the filesystem sync."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from bungalo import ipc
from bungalo.app_manager import AppManager, utcnow
from bungalo.backups.barman.receiver import Receiver, ReceiverStatus, receiver_name
from bungalo.backups.remote import RCloneSync, validate_endpoints
from bungalo.config.config import BarmanBackup, BungaloConfig
from bungalo.constants import WORKER_RCLONE_CONFIG_FILE, Service
from bungalo.logger import LOGGER
from bungalo.slack import SlackClient, notice

POLL = 60


def readiness_file(job: BarmanBackup) -> Path:
    """Keep the last successful streaming check in the launcher's private tmpfs."""
    return ipc.RUN / f"{receiver_name(job)}.ready"


async def run_barman_backups(
    config: BungaloConfig, *, supervised: bool = False
) -> None:
    """Supervise streaming, scheduled base backups and isolated recovery until cancelled."""
    if not config.backups.barman:
        raise ValueError("Add a [[backups.barman]] job to configure physical backups")
    slack = SlackClient.from_config(config.slack, config.backups.slack_channel)
    network = "bungalo-egress" if supervised else "bridge"
    await asyncio.gather(
        *(
            _Supervisor(
                Receiver(job, network), config, slack, supervised=supervised
            ).run()
            for job in config.backups.barman
        )
    )


class _Supervisor:
    def __init__(
        self,
        receiver: Receiver,
        config: BungaloConfig,
        slack: SlackClient,
        *,
        supervised: bool = False,
    ):
        self.receiver = receiver
        self.supervised = supervised
        self.config = config
        self.slack = slack
        self.name = f"barman_{receiver.job.name}"
        self.manager = AppManager.get()
        self.problems: list[str] = []
        self.last_restore: datetime | None = None
        self.retry_at = utcnow()
        self.work: asyncio.Task[None] | None = None

    async def run(self) -> None:
        """Retry this cluster independently of other Bungalo services."""
        while True:
            try:
                async with self.receiver.running():
                    await self._watch()
            except Exception as exc:
                await self._report(
                    [f"Receiver unavailable. {exc or type(exc).__name__}"], "Retrying"
                )
                await asyncio.sleep(POLL)

    async def _watch(self) -> None:
        starting = True
        try:
            while self.receiver.container.returncode is None:
                try:
                    delay = await self._poll(starting)
                except Exception as exc:
                    self._set_ready(False)
                    await self._report(
                        [f"Receiver check failed. {exc or type(exc).__name__}"],
                        "Retrying",
                    )
                    delay = POLL
                starting = False
                await asyncio.sleep(delay)
            raise RuntimeError("Barman container stopped")
        finally:
            self._set_ready(False)
            if self.work:
                self.work.cancel()
                await asyncio.gather(self.work, return_exceptions=True)
                self.work = None

    async def _poll(self, starting: bool) -> int:
        job = self.receiver.job
        status, pending = await self.receiver.maintain()
        if starting and not status.active and status.status != "lost":
            self._set_ready(False)
            return 5

        latest = await self.receiver.latest()
        self._set_ready(bool(status.active))
        now = utcnow()
        problems = _warnings(status)
        if pending and latest:
            self.last_restore = None
            problems.append(
                "WAL gap. A new base backup is required. The gap cannot be replayed"
            )
        if latest and now - latest[1] > 2 * job.interval:
            problems.append("Base backup overdue")

        if (
            status.active
            and (self.work is None or self.work.done())
            and now >= self.retry_at
        ):
            if pending or not latest or now - latest[1] >= job.interval:
                self.work = asyncio.create_task(self._work(None))
            elif (
                not self.last_restore or now - self.last_restore >= job.restore_interval
            ):
                self.work = asyncio.create_task(self._work(latest[0]))

        base = f"{latest[1]:%Y-%m-%d %H:%M UTC}" if latest else "pending"
        lag = "unknown" if status.lag is None else f"{status.lag:,} bytes"
        detail = (
            f"Latest base {base}. WAL lag {lag}. "
            f"Catalog free {status.free / 1024**3:.1f} GiB"
        )
        await self._report(problems, detail)
        return POLL

    def _set_ready(self, connected: bool) -> None:
        if self.supervised:
            path = readiness_file(self.receiver.job)
            if connected:
                path.touch()
            else:
                path.unlink(missing_ok=True)

    async def _work(self, base: str | None) -> None:
        job = self.receiver.job
        action = "restore" if base else "backup"
        service = f"{self.name}_{action}"
        interval = job.restore_interval if base else job.interval
        await self.manager.update_service(
            service,
            state="running",
            detail=f"Verifying {base}" if base else "Taking a base backup",
        )
        try:
            if base:
                detail = await self._verify(base)
                self.last_restore = utcnow()
            else:
                detail = f"Completed base backup {await self.receiver.backup()}"
            state = "idle"
        except Exception as exc:
            detail = f"{action} failed. {exc or type(exc).__name__}"
            state = "error"
            interval = timedelta(minutes=15)
            self.retry_at = utcnow() + interval
        await self.manager.mark_service_run(
            service,
            state=state,
            detail=detail,
            interval_seconds=interval.total_seconds(),
        )
        await self._notify(
            f"{action.capitalize()} {'failed' if state == 'error' else 'succeeded'}",
            detail,
        )

    async def _verify(self, backup_id: str) -> str:
        job = self.receiver.job
        if not job.output:
            await self.receiver.drill(backup_id)
            return "Recovered cluster passed SQL check"

        with TemporaryDirectory() as tmp:
            archive = Path(tmp) / "recovery.tar.gz"
            with archive.open("wb") as stream:
                await self.receiver.drill(backup_id, stream)
            target = (
                f"{job.output.endpoint_nickname}:{job.output.full_path.rstrip('/')}"
                f"/barman-{job.name}/{utcnow():%Y%m%dT%H%M%S%fZ}-{backup_id}.tar.gz"
            )
            if self.supervised:
                # Stream only verified bytes to the worker. Its /tmp is memory-backed.
                command = [
                    "docker",
                    "exec",
                    "-i",
                    "-e",
                    f"RCLONE_CONFIG={WORKER_RCLONE_CONFIG_FILE}",
                    Service.WORKER.container_name,
                    "timeout",
                    "-k",
                    "10",
                    "86400",
                    "sh",
                    "-ec",
                    'rclone rcat --size "$1" -- "$2.partial" && rclone moveto --immutable -- "$2.partial" "$2"',
                    "export",
                    str(archive.stat().st_size),
                    target,
                ]
            else:
                path = Path(tmp) / "rclone.conf"
                endpoints = validate_endpoints(
                    [
                        nas
                        for nas in self.config.endpoints.nas
                        if nas.validate_path(job.output)
                    ]
                )
                await RCloneSync(path, endpoints, [], self.slack).write_config()
                command = [
                    "rclone",
                    "copyto",
                    "--config",
                    str(path),
                    "--immutable",
                    "--",
                    str(archive),
                    target,
                ]
            with archive.open("rb") as stream:
                process = await asyncio.create_subprocess_exec(*command, stdin=stream)
                try:
                    async with asyncio.timeout(86430):
                        if await process.wait():
                            raise RuntimeError("SQL check passed but NAS export failed")
                except (TimeoutError, asyncio.CancelledError):
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
                    raise
            return f"Recovered cluster passed SQL check. Saved to {target}"

    async def _report(self, problems: list[str], detail: str) -> None:
        await self.manager.mark_service_run(
            self.name,
            state="error" if problems else "running",
            detail=". ".join([*problems, detail]),
            interval_seconds=POLL,
        )
        if problems != self.problems:
            await self._notify(
                "Attention needed" if problems else "Streaming resumed",
                ". ".join(problems) or detail,
            )
            self.problems = problems

    async def _notify(self, status: str, detail: str) -> None:
        try:
            await self.slack.create_status(
                notice(f"Barman {self.receiver.job.name}", status, detail)
            )
        except Exception:
            LOGGER.exception("Could not deliver Barman notification")


def _warnings(status: ReceiverStatus) -> list[str]:
    problems = []
    if not status.active:
        problems.append("WAL receiver disconnected")
    if status.lag is not None and status.lag > 16 * 1024**2:
        problems.append("WAL receiver more than 16 MiB behind")
    if status.status == "unreserved" or (
        status.remaining is not None
        and status.remaining < status.limit_mb * 1024**2 / 4
    ):
        problems.append("Less than 25% of the primary's WAL allowance remains")
    if status.free < status.size / 10:
        problems.append("Less than 10% of the catalog disk is free")
    if status.archive_errors:
        problems.append("Barman found WAL files in the archive errors directory")
    if status.archive_stalled:
        problems.append("Completed WAL has waited at least five minutes for archiving")
    return problems
