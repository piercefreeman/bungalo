import asyncio
import socket
import sys

import uvicorn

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
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            try:
                # An IP bind alone also accepts traffic arriving on LAN interfaces.
                listener.setsockopt(
                    socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0"
                )
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((root.self_ip, port))
            except OSError as exc:
                LOGGER.warning("Dashboard unavailable, retrying in 15s: %s", exc)
                await asyncio.sleep(15)
                continue
            await uvicorn.Server(config).serve(sockets=[listener])
            return
