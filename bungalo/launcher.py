"""Trusted DinD supervisor. Only registered plugins reach Docker."""

import asyncio

from bungalo.config import BungaloConfig
from bungalo.logger import LOGGER
from bungalo.plugins.base import Start
from bungalo.plugins.registry import WORKLOADS, enabled_plugins


async def supervise(name: str, start: Start) -> None:
    while True:
        try:
            await start()
        except Exception as exc:
            # A failed mount or validation error may contain credentials.
            LOGGER.error("Restarting %s after %s", name, type(exc).__name__)
        await asyncio.sleep(10)


async def main(config: BungaloConfig) -> None:
    # Clear stopped children left by the previous daemon, including disabled ones.
    cleanup = await asyncio.create_subprocess_exec(
        "docker",
        "rm",
        *(service.container_name for service in WORKLOADS),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await cleanup.wait()
    tasks = []
    for plugin in enabled_plugins(config):
        for name, start in plugin.helpers(config):
            tasks.append(supervise(name, start))
        tasks.append(supervise(plugin.service, plugin.bind(config)))
    await asyncio.gather(*tasks)
