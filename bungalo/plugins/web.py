"""Tailscale dashboard. The launcher hands the web child a listening socket."""

import os
import subprocess
from functools import partial
from pathlib import Path

from bungalo import ipc
from bungalo.config import BungaloConfig
from bungalo.config.config import RootConfig
from bungalo.constants import Service
from bungalo.dashboard import serve_dashboard
from bungalo.plugins.base import Container, Helpers, Workload


def dashboard_port() -> int:
    return int(os.environ.get("BUNGALO_NEXT_PORT", "80"))


def helpers(config: BungaloConfig) -> Helpers:
    assert config.root.self_ip
    directory = ipc.RUN / "launcher"
    directory.mkdir(mode=0o755, exist_ok=True)
    yield (
        "dashboard listener",
        partial(
            ipc.offer_listener,
            config.root.self_ip,
            dashboard_port(),
            directory / "listener",
        ),
    )
    yield "launcher status", partial(ipc.publish, directory, metrics=True)


def configure(config: BungaloConfig, container: Container) -> RootConfig:
    container.network = "none"
    container.mount(Path("/app/frontend/out"))
    container.options.extend(["-e", f"BUNGALO_NEXT_PORT={dashboard_port()}"])
    for name in ("launcher", Service.UPS, Service.WORKER):
        container.mount(ipc.RUN / name)
    return config.root


async def run(config: RootConfig) -> None:
    await serve_dashboard(config, dashboard_port())


def ready(config: BungaloConfig) -> bool:
    listeners = subprocess.check_output(["ss", "-H", "-lnt"], text=True, timeout=5)
    return f"{config.root.self_ip}%tailscale0:{dashboard_port()}" in listeners.split()


PLUGIN = Workload[RootConfig](
    service=Service.WEB,
    enabled=lambda config: bool(config.root.dashboard_clients),
    user=65534,
    model=RootConfig,
    configure=configure,
    run=run,
    ready=ready,
    helpers=helpers,
)
