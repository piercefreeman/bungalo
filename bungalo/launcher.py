"""Trusted DinD supervisor. Only fixed workload definitions reach Docker."""

import asyncio
import json
import os
import pwd
import stat
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from bungalo import ipc
from bungalo.backups.nas import mount_smb
from bungalo.config import BungaloConfig
from bungalo.constants import Role
from bungalo.logger import LOGGER
from bungalo.plugins import home_assistant, jellyfin

DATA = Path("~/.bungalo").expanduser()
RUN = ipc.RUN
PRIVATE = Path("/run/private")
PORT = int(os.environ.get("BUNGALO_NEXT_PORT", "80"))


def private_file(path: Path, contents: bytes, uid: int):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_bytes(contents)
    path.chmod(0o400)
    os.chown(path, uid, -1)


def worker_config(config: BungaloConfig, directory: Path, uid: int) -> dict[str, Any]:
    data = config.model_dump(
        mode="json", include={"backups", "iphoto", "media_ingest", "slack"}
    )
    data["slack"]["app_token"] = ""
    used = {
        loc.endpoint_nickname
        for pair in config.backups.sync
        for loc in (pair.src, pair.dst)
    }
    if config.media_ingest:
        used.add(config.media_ingest.ssh_endpoint)
        if transcode := config.media_ingest.transcode:
            template = (
                Path(transcode.template).expanduser().relative_to(DATA / "media_ingest")
            )
            if ".." in template.parts:
                raise ValueError("Invalid transcode template")
            data["media_ingest"]["transcode"]["template"] = str(
                Path("/state/media_ingest") / template
            )
    endpoints = data["endpoints"] = {}
    for kind in ("nas", "b2", "sftp"):
        endpoints[kind] = []
        for i, endpoint in enumerate(getattr(config.endpoints, kind)):
            photos = (
                kind == "nas"
                and config.iphoto
                and endpoint.nickname == config.iphoto.output.endpoint_nickname
            )
            if endpoint.nickname not in used and not photos:
                continue
            fields = endpoint.model_dump(mode="json")
            for k, value in endpoint:
                if isinstance(value, SecretStr):
                    fields[k] = (
                        value.get_secret_value() if endpoint.nickname in used else ""
                    )
            if kind == "sftp":
                for key in ("key_file", "known_hosts_file"):
                    source = Path(fields[key]).expanduser().resolve(strict=True)
                    if (
                        source.parent not in (DATA / "ssh", Path("/run/backup-ssh"))
                        or source == DATA / "ssh/ups-known_hosts"
                    ):
                        raise ValueError(
                            "SFTP files must be dedicated files under ~/.bungalo/ssh"
                        )
                    name = f"sftp-{i}-{key}"
                    private_file(directory / name, source.read_bytes(), uid)
                    fields[key] = str(PRIVATE / name)
            endpoints[kind].append(fields)
    return data


def role_config(
    role: Role, config: BungaloConfig, directory: Path, uid: int
) -> dict[str, Any]:
    if role == "web":
        return config.root.model_dump(mode="json")
    if role == "worker":
        return worker_config(config, directory, uid)
    if role not in ("ups", "power"):
        raise ValueError("Unknown workload")
    data = config.model_dump(mode="json", include={"nut"})
    data["backups"] = {"sync": []}
    data["slack"] = {"bot_token": "", "app_token": "", "channel": "#unused"}
    if role == "ups":
        data["slack"].update(
            channel=config.slack.channel, bot_token=config.slack.bot_token
        )
    elif config.nut.managed_hardware:
        for name in ("id_rsa", "ssh/ups-known_hosts"):
            private_file(directory / ".bungalo" / name, (DATA / name).read_bytes(), uid)
    return data


def ups_device(sysfs: Path = Path("/sys/bus/usb/devices")) -> Path:
    matches = []
    for device in sysfs.iterdir():
        if not (device / "idVendor").exists():
            continue
        if (device / "idVendor").read_text().strip() == "0764" and (
            device / "idProduct"
        ).read_text().strip() == "0601":
            bus = int((device / "busnum").read_text())
            number = int((device / "devnum").read_text())
            matches.append(Path(f"/dev/bus/usb/{bus:03}/{number:03}"))
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one CyberPower 0764:0601 UPS")
    return matches[0]


def worker_state(name: str, uid: int) -> Path:
    path = DATA / name
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Invalid state directory")
    # Migrate the previous root-owned cookie and ingest files without following links.
    for item in path.iterdir():
        info = item.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unexpected entry in worker state")
        if info.st_uid == 0:
            os.chown(item, uid, uid, follow_symlinks=False)
    os.chown(path, uid, uid)
    return path


def photo_directory(config: BungaloConfig, stack: ExitStack, uid: int) -> Path:
    assert config.iphoto
    output = config.iphoto.output
    endpoint = next(
        e for e in config.endpoints.nas if e.nickname == output.endpoint_nickname
    )
    root = stack.enter_context(
        mount_smb(
            server=endpoint.ip_address,
            share=output.drive_name,
            username=endpoint.username,
            password=endpoint.password.get_secret_value(),
            domain=endpoint.domain,
            mount_options={"uid": uid, "gid": uid},
        )
    )
    path = (root / output.path).resolve()
    if not path.is_relative_to(root) or ":" in str(path) or not root.is_mount():
        raise ValueError("Unsafe or unavailable photo destination")
    path.mkdir(parents=True, exist_ok=True)
    return path


def identity(role: Role) -> tuple[int, int]:
    if role == "ups":
        nut = pwd.getpwnam("nut")
        return nut.pw_uid, nut.pw_gid
    uid = {"web": 65534, "power": 65532, "worker": 1000}[role]
    return uid, uid


def command(role: Role, config: BungaloConfig, stack: ExitStack) -> list[str]:
    uid, gid = identity(role)
    network = "bungalo-egress"
    home = "/tmp"
    options = []
    if role == "web":
        network = "none"
        options.extend(["-v", "/app/frontend/out:/app/frontend/out:ro"])
        options.extend(["-e", f"BUNGALO_NEXT_PORT={PORT}"])
        for name in ("launcher", "ups", "worker"):
            options.extend(["-v", f"{RUN / name}:{RUN / name}:ro"])
    else:
        options.extend(["-v", f"{RUN / role}:{RUN / role}:rw"])
    if role == "ups":
        if config.nut.managed_hardware:
            options.extend(["-v", f"{RUN}/power:{RUN}/power:ro"])
        if config.nut.external:
            network = "host"
        else:
            device = ups_device()
            if not device.is_char_device():
                raise RuntimeError("UPS device unavailable")
            options.extend(
                [
                    "--device",
                    f"{device}:{device}:rw",
                    "--group-add",
                    str(device.stat().st_gid),
                    "--tmpfs",
                    f"/run/nut:uid={uid},gid={gid},mode=0700,nosuid,nodev,noexec",
                ]
            )
    if role == "power":
        home = str(PRIVATE)
    if role == "worker":
        if config.root.dashboard_clients:
            options.extend(
                ["-e", f"BUNGALO_DASHBOARD_URL=http://{config.root.self_ip}:{PORT}"]
            )
        if config.iphoto:
            options.extend(
                [
                    "-v",
                    f"{photo_directory(config, stack, uid)}:/photos:rw",
                    "-v",
                    f"{worker_state('pyicloud', uid)}:/state/pyicloud:rw",
                ]
            )
        if config.media_ingest:
            options.extend(
                ["-v", f"{worker_state('media_ingest', uid)}:/state/media_ingest:rw"]
            )
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        f"bungalo-{role}",
        "--network",
        network,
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
        f"{RUN}/private-{role}:{PRIVATE}:ro",
        "-e",
        f"HOME={home}",
        "-e",
        f"USER=bungalo-{role}",
        "-e",
        f"BUNGALO_ROLE={role}",
        "-e",
        "PYTHONUNBUFFERED=1",
        *options,
        "-w",
        "/app",
        os.environ["BUNGALO_RUNTIME"],
        "/app/.venv/bin/python",
        "-B",
        "-m",
        "bungalo.roles",
    ]


async def workload(role: Role, config: BungaloConfig):
    uid, _ = identity(role)
    directory = RUN / f"private-{role}"
    directory.mkdir(mode=0o755, exist_ok=True)
    payload = role_config(role, config, directory, uid)
    private_file(directory / "config.json", json.dumps(payload).encode(), uid)
    stack = ExitStack()
    try:
        args = await asyncio.to_thread(command, role, config, stack)
        process = await asyncio.create_subprocess_exec(*args)
        code = await process.wait()
        raise RuntimeError(f"{role} exited ({code})")
    finally:
        await asyncio.to_thread(stack.close)


async def supervise(name: str, start):
    while True:
        try:
            await start()
        except Exception as exc:
            # A failed mount or validation error may contain credentials.
            LOGGER.error("Restarting %s after %s", name, type(exc).__name__)
        await asyncio.sleep(10)


async def bluez_proxy():
    directory = RUN / "bluez"
    directory.mkdir(mode=0o755, exist_ok=True)
    process = await asyncio.create_subprocess_exec(
        "setpriv",
        "--bounding-set=-all",
        "--no-new-privs",
        "xdg-dbus-proxy",
        "unix:path=/run/dbus/system_bus_socket",
        str(directory / "system_bus_socket"),
        "--filter",
        "--talk=org.bluez",
    )
    await process.wait()


async def main(config: BungaloConfig):
    roles: list[Role] = ["ups", "worker"]
    if config.nut.managed_hardware:
        roles.insert(0, "power")
    tasks = []
    if config.root.dashboard_clients and config.root.self_ip:
        roles.append("web")
        tasks.extend(
            [
                ipc.offer_listener(
                    config.root.self_ip, PORT, RUN / "launcher/listener"
                ),
                ipc.publish(RUN / "launcher", metrics=True),
            ]
        )
    for name in ("launcher", *roles):
        path = RUN / name
        path.mkdir(mode=0o755, exist_ok=True)
        if name != "launcher":
            os.chown(path, *identity(name))
    for role in roles:
        tasks.append(supervise(role, partial(workload, role, config)))
    if config.media_server:
        tasks.append(supervise("jellyfin", lambda: jellyfin.run_jellyfin(config)))
    if config.home_assistant.enabled:
        if Path("/run/dbus/system_bus_socket").is_socket():
            tasks.append(supervise("BlueZ filter", bluez_proxy))
        tasks.append(
            supervise(
                "home_assistant", lambda: home_assistant.run_home_assistant(config)
            )
        )
    await asyncio.gather(*tasks)
