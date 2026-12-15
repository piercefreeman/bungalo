"""Shared launcher contract. Plugin definitions are trusted application code."""

import asyncio
import os
import pwd
import socket
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from bungalo import ipc
from bungalo.config import BungaloConfig
from bungalo.config.config import SlackConfig
from bungalo.constants import Service

DATA = Path("~/.bungalo").expanduser()
PRIVATE = Path("/run/private")

type Start = Callable[[], Awaitable[None]]
type Helpers = Iterable[tuple[str, Start]]


@dataclass(frozen=True, kw_only=True)
class Plugin(ABC):
    service: Service
    enabled: Callable[[BungaloConfig], bool] = lambda _: True
    ready: Callable[[BungaloConfig], bool] = lambda _: True
    companions: tuple[Service, ...] = ()
    helpers: Callable[[BungaloConfig], Helpers] = lambda _: ()

    def container_names(self, config: BungaloConfig) -> Iterable[str]:
        return (s.container_name for s in (self.service, *self.companions))

    @abstractmethod
    def bind(self, config: BungaloConfig) -> Start:
        """Prepare shared resources once and return the restartable entrypoint."""


@dataclass(frozen=True, kw_only=True)
class Integration(Plugin):
    """A plugin that manages its own Docker image and lifecycle."""

    start: Callable[[BungaloConfig], Awaitable[None]]

    def bind(self, config: BungaloConfig) -> Start:
        return partial(self.start, config)


@dataclass(kw_only=True)
class Container:
    """Per-launch resources. A retry gets fresh mounts and options."""

    directory: Path
    uid: int
    gid: int
    stack: ExitStack
    network: Literal["none", "bungalo-egress", "host"] = "bungalo-egress"
    home: Path = Path("/tmp")
    options: list[str] = field(default_factory=list)

    def mount(
        self, source: Path, target: str | None = None, *, writable: bool = False
    ) -> None:
        mode = "rw" if writable else "ro"
        self.options.extend(["-v", f"{source}:{target or source}:{mode}"])


@dataclass(frozen=True, kw_only=True)
class Workload[T: BaseModel](Plugin):
    """A non-root Bungalo child. Only its typed private config crosses the boundary."""

    user: int | str
    model: type[T]
    configure: Callable[[BungaloConfig, Container], T]
    run: Callable[[T], Awaitable[None]]
    serialization_context: object | None = None

    def identity(self) -> tuple[int, int]:
        if isinstance(self.user, int):
            return self.user, self.user
        account = pwd.getpwnam(self.user)
        return account.pw_uid, account.pw_gid

    def bind(self, config: BungaloConfig) -> Start:
        path = ipc.RUN / self.service
        path.mkdir(mode=0o755, exist_ok=True)
        os.chown(path, *self.identity())
        return partial(self.start, config)

    def command(self, config: BungaloConfig, stack: ExitStack) -> list[str]:
        uid, gid = self.identity()
        directory = ipc.RUN / f"private-{self.service}"
        directory.mkdir(mode=0o755, exist_ok=True)
        container = Container(directory=directory, uid=uid, gid=gid, stack=stack)
        payload = self.configure(config, container)
        # BungaloConfig subclasses the worker and UPS models and holds additional secrets.
        if type(payload) is not self.model:
            raise TypeError(f"Unexpected private config for {self.service}")
        private_file(
            directory / "config.json",
            payload.model_dump_json(context=self.serialization_context).encode(),
            uid,
        )
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            self.service.container_name,
            "--network",
            container.network,
            "--read-only",
            "--user",
            f"{uid}:{gid}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=256",
            "--tmpfs",
            "/tmp:mode=1777,nosuid,nodev,noexec",
            "-v",
            "/usr:/usr:ro",
            "-v",
            "/app/.venv:/app/.venv:ro",
            "-v",
            "/app/bungalo:/app/bungalo:ro",
            "-v",
            f"{directory}:{PRIVATE}:ro",
            "-e",
            f"HOME={container.home}",
            "-e",
            f"USER={self.service.container_name}",
            "-e",
            f"BUNGALO_ROLE={self.service}",
            "-e",
            "PYTHONUNBUFFERED=1",
            *container.options,
            "-w",
            "/app",
            os.environ["BUNGALO_RUNTIME"],
            "/app/.venv/bin/python",
            "-B",
            "-m",
            "bungalo.roles",
        ]

    async def start(self, config: BungaloConfig) -> None:
        stack = ExitStack()
        try:
            args = await asyncio.to_thread(self.command, config, stack)
            process = await asyncio.create_subprocess_exec(*args)
            code = await process.wait()
            raise RuntimeError(f"{self.service} exited ({code})")
        finally:
            await asyncio.to_thread(stack.close)

    async def run_child(self, data: bytes) -> None:
        await self.run(self.model.model_validate_json(data))


def port_ready(port: int) -> bool:
    with socket.create_connection(("127.0.0.1", port), timeout=2):
        return True


def notification_slack(slack: SlackConfig) -> SlackConfig:
    return SlackConfig(channel=slack.channel, bot_token=slack.bot_token, app_token="")


def private_file(path: Path, contents: bytes, uid: int) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_bytes(contents)
    path.chmod(0o400)
    os.chown(path, uid, -1)
