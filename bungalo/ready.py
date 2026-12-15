"""Read-only startup check for setup.sh."""

import os
import socket
import subprocess

from bungalo.cli import get_config


def ready() -> bool:
    config = get_config()
    required = {"bungalo-ups", "bungalo-worker"}
    ports = []
    if config.root.dashboard_clients:
        required.add("bungalo-web")
    if config.nut.managed_hardware:
        required.add("bungalo-power")
    if config.media_server:
        required.add("bungalo-jellyfin")
        ports.append(8096)
    if config.home_assistant.enabled:
        required.update(("bungalo-home-assistant", "bungalo-matter-server"))
        ports.extend([config.home_assistant.port, 5580])
    running = subprocess.check_output(
        ["docker", "ps", "--format", "{{.Names}}"], text=True, timeout=10
    )
    if not required.issubset(running.splitlines()):
        return False
    for port in ports:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    if config.root.dashboard_clients:
        port = int(os.environ.get("BUNGALO_NEXT_PORT", "80"))
        listeners = subprocess.check_output(["ss", "-H", "-lnt"], text=True, timeout=5)
        if f"{config.root.self_ip}%tailscale0:{port}" not in listeners.split():
            return False
    status = subprocess.check_output(
        ["docker", "exec", "bungalo-ups", "upsc", "ups@localhost", "ups.status"],
        text=True,
        timeout=10,
    )
    return bool(status.strip())


if __name__ == "__main__":
    try:
        raise SystemExit(0 if ready() else 1)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(1)
