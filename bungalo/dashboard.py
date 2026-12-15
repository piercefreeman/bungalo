import asyncio
import sys

import uvicorn

from bungalo import ipc
from bungalo.config.config import RootConfig
from bungalo.logger import LOGGER
from bungalo.web_server import create_app


async def serve_dashboard(root: RootConfig, port: int) -> None:
    """Wait for tailscale0 without opening a fallback listener."""
    if not root.self_ip or not root.dashboard_clients:
        return

    if sys.platform != "linux":
        LOGGER.error("Dashboard requires Linux with a tailscale0 interface")
        return

    app = create_app(root, port)
    config = uvicorn.Config(app, proxy_headers=False, ws="none")
    while True:
        try:
            with await asyncio.to_thread(
                ipc.receive_listener, ipc.RUN / "launcher/listener"
            ) as listener:
                await uvicorn.Server(config).serve(sockets=[listener])
                return
        except OSError as exc:
            LOGGER.warning("Waiting for Tailscale listener: %s", exc)
            await asyncio.sleep(5)
