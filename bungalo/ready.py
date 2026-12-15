"""Read-only startup check for setup.sh."""

import os
import socket
import subprocess

from bungalo.cli import get_config
from bungalo.constants import JELLYFIN_PORT, MATTER_PORT, Service


def ready() -> bool:
    config = get_config()
    required: set[Service] = set(config.roles)
    ports = []
    if config.media_server:
        required.add(Service.JELLYFIN)
        ports.append(JELLYFIN_PORT)
    if config.home_assistant.enabled:
        required.update((Service.HOME_ASSISTANT, Service.MATTER_SERVER))
        ports.extend([config.home_assistant.port, MATTER_PORT])
    running = subprocess.check_output(
        ["docker", "ps", "--format", "{{.Names}}"], text=True, timeout=10
    )
    if not {service.container_name for service in required}.issubset(
        running.splitlines()
    ):
        return False
    for port in ports:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    if Service.WEB in required:
        port = int(os.environ.get("BUNGALO_NEXT_PORT", "80"))
        listeners = subprocess.check_output(["ss", "-H", "-lnt"], text=True, timeout=5)
        if f"{config.root.self_ip}%tailscale0:{port}" not in listeners.split():
            return False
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


if __name__ == "__main__":
    try:
        raise SystemExit(0 if ready() else 1)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(1)
