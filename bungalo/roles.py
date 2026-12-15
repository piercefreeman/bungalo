"""Entrypoints for the unprivileged containers. No Docker API in these processes."""

import asyncio
import os
from pathlib import Path

from pydantic import TypeAdapter

from bungalo import ipc
from bungalo.backups.iphoto import run_iphoto_backup
from bungalo.backups.postgres import run_postgres_backups
from bungalo.backups.remote import run_remote_backup
from bungalo.backups.validation import run_validation
from bungalo.config.config import PowerConfig, RootConfig, UpsConfig, WorkerConfig
from bungalo.constants import Role, Service
from bungalo.dashboard import serve_dashboard
from bungalo.media_ingest.service import run_media_ingest
from bungalo.nut.bootstrap import check_nut_status
from bungalo.nut.cli import run_ups_monitor
from bungalo.nut.client_manager import ClientMachine, ClientManager

PRIVATE = Path("/run/private")


async def run_driver():
    driver = await asyncio.create_subprocess_exec(
        "/lib/nut/usbhid-ups", "-a", "ups", "-u", "nut", "-F"
    )
    server = await asyncio.create_subprocess_exec("/lib/nut/upsd", "-u", "nut", "-F")
    for i in range(12):
        if driver.returncode is not None or server.returncode is not None:
            raise RuntimeError("NUT exited")
        if await check_nut_status():
            break
        await asyncio.sleep(2)
    else:
        raise RuntimeError("NUT failed to initialize")
    while True:
        await asyncio.sleep(15)
        if (
            driver.returncode is not None
            or server.returncode is not None
            or not await check_nut_status()
        ):
            raise RuntimeError("NUT unavailable, rediscovering USB device")


async def main():
    role = TypeAdapter(Role).validate_python(os.environ["BUNGALO_ROLE"])
    data = (PRIVATE / "config.json").read_bytes()
    if role == Service.WEB:
        await serve_dashboard(
            RootConfig.model_validate_json(data), int(os.environ["BUNGALO_NEXT_PORT"])
        )
        return
    if role == Service.POWER:
        power = PowerConfig.model_validate_json(data)
        clients = [
            ClientMachine(c.local_ip, c.username) for c in power.managed_hardware
        ]
        await ipc.serve(
            ipc.RUN / "power/control", 2, ClientManager(clients).handle_request
        )
        return
    tasks = [ipc.publish(ipc.RUN / role)]
    if role == Service.WORKER:
        config = WorkerConfig.model_validate_json(data)
        tasks.extend(
            [
                run_remote_backup(config),
                run_validation(config),
                ipc.serve(ipc.RUN / "worker/verify", 22, ipc.verify),
            ]
        )
        if config.backups.postgres:
            tasks.append(run_postgres_backups(config))
        if config.iphoto:
            tasks.append(run_iphoto_backup(config, output=Path("/photos")))
        if config.media_ingest:
            tasks.append(run_media_ingest(config))
    elif role == Service.UPS:
        config = UpsConfig.model_validate_json(data)
        if not config.nut.external:
            tasks.append(run_driver())
            config.nut.external = True
        if config.nut.managed_hardware:
            for _ in range(20):
                if (ipc.RUN / "power/control").is_socket():
                    break
                await asyncio.sleep(0.25)
        tasks.append(run_ups_monitor(config))
    else:
        raise ValueError("Unsupported container role")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    if os.getuid() == 0:
        raise RuntimeError("Bungalo workloads require a non-root user")
    asyncio.run(main())
