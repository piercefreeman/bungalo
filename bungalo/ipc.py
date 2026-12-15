"""One-way status snapshots and local, fixed-size requests between containers."""

import asyncio
import json
import os
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID

from bungalo.app_manager import AppManager, TaskNotFoundError
from bungalo.logger import LOGGER

RUN = Path("/run/bungalo")


async def publish(directory: Path, *, metrics: bool = False) -> None:
    manager = AppManager.get()
    while True:
        state = await manager.get_state(metrics=metrics)
        temporary = directory / "next"
        temporary.write_text(json.dumps(state))
        temporary.chmod(0o644)
        temporary.replace(directory / "status")
        await asyncio.sleep(2)


def combined_state():
    state = {"services": [], "tasks": []}
    for name in ("launcher", "ups", "worker"):
        path = RUN / name / "status"
        try:
            with path.open() as stream:
                if time.time() - os.fstat(stream.fileno()).st_mtime > 20:
                    raise ValueError("expired")
                data = json.load(stream)
            if name == "launcher":
                state.update(data)
            else:
                state["services"].extend(data["services"])
                if name == "worker":
                    state["tasks"] = data["tasks"]
        except (OSError, KeyError, ValueError, TypeError):
            state["services"].append(
                {"name": name, "state": "error", "detail": "Status unavailable"}
            )
    return state


async def request(path: Path, payload: bytes) -> bool:
    async with asyncio.timeout(25):
        reader, writer = await asyncio.open_unix_connection(str(path))
        try:
            writer.write(payload)
            await writer.drain()
            writer.write_eof()
            return await reader.read(1) == b"1"
        finally:
            writer.close()


async def serve(path: Path, size: int, handle: Callable[[bytes], Awaitable[bool]]):
    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            async with asyncio.timeout(3):
                payload = await reader.readexactly(size)
                if await reader.read(1):
                    return
            ok = await handle(payload)
            writer.write(b"1" if ok else b"0")
            await writer.drain()
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    path.unlink(missing_ok=True)
    async with await asyncio.start_unix_server(receive, path, limit=128) as server:
        # Only the intended peer is given a bind mount of this directory.
        path.chmod(0o666)
        await server.serve_forever()


async def verify(payload: bytes) -> bool:
    code = payload[16:]
    if len(code) != 6 or not code.isdigit():
        return False
    try:
        await AppManager.get().submit_task_value(
            str(UUID(bytes=payload[:16])), code.decode("ascii"), icloud_only=True
        )
        return True
    except TaskNotFoundError:
        return False


async def offer_listener(ip: str, port: int, path: Path):
    """Pass only an already-listening TCP descriptor into the web network namespace."""
    if sys.platform != "linux":
        raise RuntimeError("Dashboard requires Linux")
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as handoff:
        handoff.bind(str(path))
        path.chmod(0o666)
        handoff.listen(1)
        handoff.setblocking(False)
        while True:
            channel, _ = await asyncio.get_running_loop().sock_accept(handoff)
            with channel:
                try:
                    with socket.socket() as listener:
                        listener.setsockopt(
                            socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0"
                        )
                        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        listener.bind((ip, port))
                        listener.listen(128)
                        socket.send_fds(channel, [b"1"], [listener.fileno()])
                except OSError as exc:
                    LOGGER.warning("Tailscale dashboard unavailable: %s", exc)
                    await asyncio.sleep(5)


def receive_listener(path: Path) -> socket.socket:
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(10)
        channel.connect(str(path))
        _, descriptors, _, _ = socket.recv_fds(channel, 1, 1)
    if not descriptors:
        raise OSError("Tailscale listener unavailable")
    return socket.socket(fileno=descriptors[0])
