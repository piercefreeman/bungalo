"""Read-only startup check for setup.sh."""

import subprocess

from bungalo.cli import get_config
from bungalo.plugins.registry import enabled_plugins


def ready() -> bool:
    config = get_config()
    plugins = enabled_plugins(config)
    required = {
        service.container_name
        for plugin in plugins
        for service in (plugin.service, *plugin.companions)
    }
    running = subprocess.check_output(
        ["docker", "ps", "--format", "{{.Names}}"], text=True, timeout=10
    )
    return required.issubset(running.splitlines()) and all(
        plugin.ready(config) for plugin in plugins
    )


if __name__ == "__main__":
    try:
        raise SystemExit(0 if ready() else 1)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(1)
