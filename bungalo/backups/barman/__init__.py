"""Schedule and monitor physical backups independently of the filesystem sync."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from bungalo.app_manager import AppManager, utcnow
from bungalo.backups.barman.receiver import Receiver, ReceiverStatus
from bungalo.backups.remote import RCloneSync, validate_endpoints
from bungalo.config.config import BungaloConfig
from bungalo.logger import LOGGER
from bungalo.slack import SlackClient, notice

POLL = 60


async def run_barman_backups(config: BungaloConfig) -> None:
    """Supervise streaming, scheduled base backups and isolated recovery until cancelled."""
    if not config.backups.barman:
        raise ValueError("Add a [[backups.barman]] job to configure physical backups")
    slack = SlackClient.from_config(config.slack, config.backups.slack_channel)
    await asyncio.gather(
        *(
            _Supervisor(Receiver(job), config, slack).run()
            for job in config.backups.barman
        )
    )


class _Supervisor:
    def __init__(self, receiver: Receiver, config: BungaloConfig, slack: SlackClient):
        self.receiver = receiver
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
                    await self._report(
                        [f"Receiver check failed. {exc or type(exc).__name__}"],
                        "Retrying",
                    )
                    delay = POLL
                starting = False
                await asyncio.sleep(delay)
            raise RuntimeError("Barman container stopped")
        finally:
            if self.work:
                self.work.cancel()
                await asyncio.gather(self.work, return_exceptions=True)
                self.work = None

    async def _poll(self, starting: bool) -> int:
        job = self.receiver.job
        status, pending = await self.receiver.maintain()
        if starting and not status.active and status.status != "lost":
            return 5

        latest = await self.receiver.latest()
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
                detail = await _verify(self.receiver, base, self.config, self.slack)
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


async def _verify(
    receiver: Receiver, backup_id: str, config: BungaloConfig, slack: SlackClient
) -> str:
    job = receiver.job
    if not job.output:
        await receiver.drill(backup_id)
        return "Recovered cluster passed SQL check"
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "recovery.tar.gz"
        with archive.open("wb") as stream:
            await receiver.drill(backup_id, stream)
        path = Path(tmp) / "rclone.conf"
        endpoints = validate_endpoints(config.endpoints.get_all())
        await RCloneSync(path, endpoints, [], slack).write_config()
        target = (
            f"{job.output.endpoint_nickname}:{job.output.full_path.rstrip('/')}"
            f"/barman-{job.name}/{utcnow():%Y%m%dT%H%M%SZ}-{backup_id}.tar.gz"
        )
        process = await asyncio.create_subprocess_exec(
            "rclone",
            "copyto",
            "--config",
            str(path),
            "--immutable",
            str(archive),
            target,
        )
        try:
            async with asyncio.timeout(86400):
                if await process.wait():
                    raise RuntimeError("SQL check passed but NAS export failed")
        except (TimeoutError, asyncio.CancelledError):
            process.kill()
            await process.wait()
            raise
        return f"Recovered cluster passed SQL check. Saved to {target}"
