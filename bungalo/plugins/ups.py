"""NUT monitoring with one USB device or a host-provided driver."""

import asyncio
import subprocess
from pathlib import Path

from bungalo import ipc
from bungalo.config import BungaloConfig
from bungalo.config.config import UpsConfig
from bungalo.constants import Service
from bungalo.nut.bootstrap import check_nut_status
from bungalo.nut.cli import run_ups_monitor
from bungalo.plugins import power
from bungalo.plugins.base import Container, Workload, notification_slack


def ups_device(sysfs: Path = Path("/sys/bus/usb/devices")) -> Path:
    matches = []
    for device in sysfs.iterdir():
        if not (device / "idVendor").exists():
            continue
        if (device / "idVendor").read_text().strip() == "0764" and (
            device / "idProduct"
        ).read_text().strip() == "0601":
            bus = int((device / "busnum").read_text())
            number = int((device / "devnum").read_text())
            matches.append(Path(f"/dev/bus/usb/{bus:03}/{number:03}"))
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one CyberPower 0764:0601 UPS")
    return matches[0]


def configure(config: BungaloConfig, container: Container) -> UpsConfig:
    container.mount(ipc.RUN / Service.UPS, writable=True)
    if power.PLUGIN.enabled(config):
        container.mount(ipc.RUN / Service.POWER)
    if config.nut.external:
        container.network = "host"
    else:
        device = ups_device()
        if not device.is_char_device():
            raise RuntimeError("UPS device unavailable")
        container.options.extend(
            [
                "--device",
                f"{device}:{device}:rw",
                "--group-add",
                str(device.stat().st_gid),
                "--tmpfs",
                f"/run/nut:uid={container.uid},gid={container.gid},mode=0700,nosuid,nodev,noexec",
            ]
        )
    return UpsConfig(nut=config.nut, slack=notification_slack(config.slack))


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


async def run(config: UpsConfig) -> None:
    tasks = [ipc.publish(ipc.RUN / Service.UPS)]
    if not config.nut.external:
        tasks.append(run_driver())
        config.nut.external = True
    if config.nut.managed_hardware:
        for _ in range(20):
            if (ipc.RUN / "power/control").is_socket():
                break
            await asyncio.sleep(0.25)
    tasks.append(run_ups_monitor(config))
    await asyncio.gather(*tasks)


def ready(_: BungaloConfig) -> bool:
    status = subprocess.check_output(
        [
            "docker",
            "exec",
            Service.UPS.container_name,
            "upsc",
            "ups@localhost",
            "ups.status",
        ],
        text=True,
        timeout=10,
    )
    return bool(status.strip())


PLUGIN = Workload[UpsConfig](
    service=Service.UPS,
    user="nut",
    model=UpsConfig,
    configure=configure,
    run=run,
    ready=ready,
)
