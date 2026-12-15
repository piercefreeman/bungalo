"""Entrypoint for the unprivileged Bungalo containers."""

import asyncio
import os

from bungalo.constants import Service
from bungalo.plugins.base import PRIVATE
from bungalo.plugins.registry import WORKLOADS


async def main() -> None:
    if os.getuid() == 0:
        raise RuntimeError("Bungalo workloads require a non-root user")
    service = Service(os.environ["BUNGALO_ROLE"])
    if service not in WORKLOADS:
        raise ValueError("Unsupported container role")
    await WORKLOADS[service].run_child((PRIVATE / "config.json").read_bytes())


if __name__ == "__main__":
    asyncio.run(main())
