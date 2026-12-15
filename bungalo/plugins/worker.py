"""Backup and ingest worker, including the private files it needs."""

import asyncio
import os
import stat
from contextlib import ExitStack
from functools import partial
from pathlib import Path

from pydantic import SecretStr

from bungalo import ipc
from bungalo.backups import postgres
from bungalo.backups.iphoto import run_iphoto_backup
from bungalo.backups.nas import mount_smb
from bungalo.backups.remote import run_remote_backup
from bungalo.backups.validation import run_validation
from bungalo.config import BungaloConfig
from bungalo.config.config import EndpointConfig, WorkerConfig
from bungalo.config.endpoints import PRIVATE_WORKER_FILE, EndpointBase
from bungalo.constants import Service
from bungalo.media_ingest.service import run_media_ingest
from bungalo.plugins import base, web
from bungalo.plugins.base import (
    PRIVATE,
    Container,
    Helpers,
    Workload,
    notification_slack,
    private_file,
)


def stage_sftp_file(path: str, name: str, directory: Path, uid: int) -> str:
    source = Path(path).expanduser().resolve(strict=True)
    if (
        source.parent not in (base.DATA / "ssh", Path("/run/backup-ssh"))
        or source == base.DATA / "ssh/ups-known_hosts"
    ):
        raise ValueError("SFTP files must be dedicated files under ~/.bungalo/ssh")
    private_file(directory / name, source.read_bytes(), uid)
    return str(PRIVATE / name)


def worker_config(config: BungaloConfig, directory: Path, uid: int) -> WorkerConfig:
    def used_for_backup(endpoint: EndpointBase) -> bool:
        return any(
            endpoint.validate_path(location)
            for pair in config.backups.sync
            for location in (pair.src, pair.dst)
        )

    ingest = config.media_ingest.model_copy(deep=True) if config.media_ingest else None
    if ingest and (transcode := ingest.transcode):
        template = (
            Path(transcode.template)
            .expanduser()
            .relative_to(base.DATA / "media_ingest")
        )
        if ".." in template.parts:
            raise ValueError("Invalid transcode template")
        transcode.template = str(Path("/state/media_ingest") / template)

    endpoints = EndpointConfig(
        b2=[e for e in config.endpoints.b2 if used_for_backup(e)], nas=[], sftp=[]
    )
    for nas in config.endpoints.nas:
        if used_for_backup(nas) or any(
            job.output and nas.validate_path(job.output)
            for job in config.backups.barman
        ):
            endpoints.nas.append(nas)
        elif config.iphoto and nas.validate_path(config.iphoto.output):
            # The launcher mounts this destination. Only rclone needs NAS credentials.
            photos = nas.model_copy()
            photos.password = SecretStr("")
            photos.encrypt_key = None
            endpoints.nas.append(photos)

    ssh_endpoints = {job.ssh_endpoint for job in config.backups.postgres}
    if ingest:
        ssh_endpoints.add(ingest.ssh_endpoint)
    for i, sftp in enumerate(config.endpoints.sftp):
        if not used_for_backup(sftp) and sftp.nickname not in ssh_endpoints:
            continue
        endpoint = sftp.model_copy()
        endpoint.key_file = stage_sftp_file(
            sftp.key_file, f"sftp-{i}-key_file", directory, uid
        )
        endpoint.known_hosts_file = stage_sftp_file(
            sftp.known_hosts_file, f"sftp-{i}-known_hosts_file", directory, uid
        )
        endpoints.sftp.append(endpoint)

    return WorkerConfig(
        slack=notification_slack(config.slack),
        # Only the Barman integration needs the primary's replication credentials.
        backups=config.backups.model_copy(update={"barman": []}),
        iphoto=config.iphoto,
        media_ingest=ingest,
        endpoints=endpoints,
    )


def worker_state(name: str, uid: int) -> Path:
    path = base.DATA / name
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


def helpers(config: BungaloConfig) -> Helpers:
    if config.backups.postgres:
        postgres.RESTORE_DIR.mkdir(mode=0o755, exist_ok=True)
        for job in config.backups.postgres:
            yield f"restore {job.name}", partial(postgres.serve_restores, job)


def configure(config: BungaloConfig, container: Container) -> WorkerConfig:
    uid = container.uid
    payload = worker_config(config, container.directory, uid)
    container.mount(ipc.RUN / Service.WORKER, writable=True)
    if config.backups.postgres:
        container.mount(postgres.RESTORE_DIR)
    if web.PLUGIN.enabled(config):
        container.options.extend(
            [
                "-e",
                f"BUNGALO_DASHBOARD_URL=http://{config.root.self_ip}:{web.dashboard_port()}",
            ]
        )
    if config.iphoto:
        container.mount(
            photo_directory(config, container.stack, uid), "/photos", writable=True
        )
        container.mount(worker_state("pyicloud", uid), "/state/pyicloud", writable=True)
    if config.media_ingest:
        container.mount(
            worker_state("media_ingest", uid), "/state/media_ingest", writable=True
        )
    return payload


async def run(config: WorkerConfig) -> None:
    tasks = [
        ipc.publish(ipc.RUN / Service.WORKER),
        run_remote_backup(config),
        run_validation(config),
        ipc.serve(ipc.RUN / "worker/verify", 22, ipc.verify),
    ]
    if config.backups.postgres:
        tasks.append(postgres.run_postgres_backups(config))
    if config.iphoto:
        tasks.append(run_iphoto_backup(config, output=Path("/photos")))
    if config.media_ingest:
        tasks.append(run_media_ingest(config))
    await asyncio.gather(*tasks)


PLUGIN = Workload[WorkerConfig](
    service=Service.WORKER,
    user=1000,
    model=WorkerConfig,
    configure=configure,
    run=run,
    helpers=helpers,
    serialization_context=PRIVATE_WORKER_FILE,
)
