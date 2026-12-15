"""Appliance control. Only this child receives the shutdown key."""

from bungalo import ipc
from bungalo.config import BungaloConfig
from bungalo.config.config import PowerConfig
from bungalo.constants import Service
from bungalo.nut.client_manager import ClientMachine, ClientManager
from bungalo.plugins import base
from bungalo.plugins.base import PRIVATE, Container, Workload, private_file


def configure(config: BungaloConfig, container: Container) -> PowerConfig:
    container.home = PRIVATE
    container.mount(ipc.RUN / Service.POWER, writable=True)
    for name in ("id_rsa", "ssh/ups-known_hosts"):
        private_file(
            container.directory / ".bungalo" / name,
            (base.DATA / name).read_bytes(),
            container.uid,
        )
    return PowerConfig(managed_hardware=config.nut.managed_hardware)


async def run(config: PowerConfig) -> None:
    clients = [ClientMachine(c.local_ip, c.username) for c in config.managed_hardware]
    await ipc.serve(ipc.RUN / "power/control", 2, ClientManager(clients).handle_request)


PLUGIN = Workload[PowerConfig](
    service=Service.POWER,
    enabled=lambda config: bool(config.nut.managed_hardware),
    user=65532,
    model=PowerConfig,
    configure=configure,
    run=run,
)
