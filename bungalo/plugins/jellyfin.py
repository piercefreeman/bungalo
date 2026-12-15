import asyncio
import os
import subprocess
from contextlib import ExitStack
from pathlib import Path

from bungalo.app_manager import AppManager
from bungalo.backups.nas import mount_smb
from bungalo.config import BungaloConfig
from bungalo.config.config import MediaServerConfig
from bungalo.config.endpoints import NASEndpoint
from bungalo.constants import JELLYFIN_PORT, Service
from bungalo.logger import CONSOLE
from bungalo.plugins.base import Integration, port_ready
from bungalo.slack import SlackClient, notice

JELLYFIN_IMAGE = "jellyfin/jellyfin@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771"
CONTAINER_NAME = Service.JELLYFIN.container_name
ENV_PASSTHROUGH = ("JELLYFIN_UID", "JELLYFIN_GID")
DOCKER_READY_TIMEOUT = 60  # seconds


def _get_root() -> Path:
    """Return the root directory for Jellyfin runtime data."""
    return Path(
        os.environ.get("BUNGALO_JELLYFIN_ROOT", "~/.bungalo/jellyfin")
    ).expanduser()


def _ensure_directories() -> tuple[Path, Path]:
    """
    Ensure the default directory structure required for Jellyfin exists.

    Returns:
        Tuple of (config_dir, mount_root).
    """
    root = _get_root()
    config_dir = root / "config"
    mount_root = root / "mounts"

    config_dir.mkdir(parents=True, exist_ok=True)
    mount_root.mkdir(parents=True, exist_ok=True)
    return config_dir, mount_root


def _cleanup_stale_mounts(mount_root: Path) -> None:
    """
    Clean up any stale mounts from previous container runs.

    Similar to how NUT cleans up stale PID files, we need to clean up mounts
    that may have persisted from a previous container instance that didn't
    shut down cleanly.
    """
    if not mount_root.exists():
        return

    for mount_dir in mount_root.iterdir():
        if not mount_dir.is_dir():
            continue

        if mount_dir.is_mount():
            CONSOLE.print(f"Found stale mount at '{mount_dir}', cleaning up...")
            try:
                subprocess.run(
                    ["umount", str(mount_dir)], check=True, capture_output=True
                )
                CONSOLE.print(f"Successfully unmounted '{mount_dir}'")
            except subprocess.CalledProcessError as exc:
                stderr = (
                    exc.stderr.decode("utf-8", errors="ignore").strip()
                    if exc.stderr
                    else ""
                )
                CONSOLE.print(
                    f"Warning: Failed to unmount '{mount_dir}': {stderr}. "
                    "Attempting lazy unmount..."
                )
                try:
                    # Try lazy unmount as fallback
                    subprocess.run(
                        ["umount", "-l", str(mount_dir)],
                        check=True,
                        capture_output=True,
                    )
                    CONSOLE.print(f"Successfully lazy unmounted '{mount_dir}'")
                except subprocess.CalledProcessError:
                    CONSOLE.print(
                        f"Error: Could not unmount '{mount_dir}'. "
                        "Manual cleanup may be required."
                    )
                    # Don't raise - continue trying to clean up other mounts


def _resolve_nas_endpoints(config: BungaloConfig) -> dict[str, NASEndpoint]:
    endpoints_by_nickname = {
        endpoint.nickname: endpoint for endpoint in config.endpoints.nas
    }
    if not endpoints_by_nickname:
        raise ValueError("No NAS endpoints configured, cannot mount media shares")
    return endpoints_by_nickname


async def _ensure_docker_ready() -> None:
    """
    Ensure the inner Docker daemon is ready to accept commands.

    The entrypoint script should have already started dockerd, but this provides
    an additional safety check in case jellyfin is run independently.
    """
    CONSOLE.print("Verifying Docker daemon is ready...")

    for attempt in range(DOCKER_READY_TIMEOUT):
        process = await asyncio.create_subprocess_exec(
            "docker",
            "info",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        returncode = await process.wait()

        if returncode == 0:
            CONSOLE.print("Docker daemon is ready!")
            return

        if attempt == 0:
            CONSOLE.print("Docker daemon not yet ready, waiting...")

        await asyncio.sleep(1)

    raise RuntimeError(
        f"Docker daemon not ready after {DOCKER_READY_TIMEOUT}s. "
        "Ensure the container is running with --privileged and dockerd is started."
    )


async def _remove_existing_container() -> None:
    """Best-effort removal of an existing Jellyfin container with our managed name."""
    process = await asyncio.create_subprocess_exec(
        "docker",
        "rm",
        "-f",
        CONTAINER_NAME,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.wait()


def _build_env_args(media_config: MediaServerConfig) -> list[str]:
    env_args: list[str] = []
    # Always default timezone to UTC if host is not configured.
    timezone = os.environ.get("TZ", "UTC")
    env_args.extend(["-e", f"TZ={timezone}"])

    for var in ENV_PASSTHROUGH:
        value = os.environ.get(var)
        if value:
            env_args.extend(["-e", f"{var}={value}"])
    return env_args


async def run_jellyfin(config: BungaloConfig) -> None:
    """
    Launch the Jellyfin media server container after mounting configured NAS paths.

    This function runs Jellyfin via Docker-in-Docker: the inner Docker daemon
    (started by our entrypoint script) spawns the Jellyfin container. Because
    Jellyfin runs inside our container's Docker daemon, it can access our mounted
    NAS shares via volume mounts.
    """
    app_manager = AppManager.get()
    AppManager.register_port_check("jellyfin", JELLYFIN_PORT)
    service_name = "jellyfin"

    media_config = config.media_server
    if not media_config:
        raise ValueError("Media server config not defined")
    slack_client = SlackClient.from_config(config.slack, media_config.slack_channel)
    if media_config.plugin != "jellyfin":
        raise ValueError(
            f"Unsupported media server plugin '{media_config.plugin}', expected 'jellyfin'"
        )

    # Ensure Docker daemon is ready for Docker-in-Docker
    await _ensure_docker_ready()

    stack = ExitStack()
    try:
        volume_args = await asyncio.to_thread(
            _media_volumes, config, media_config, stack
        )
        env_args = _build_env_args(media_config)
        docker_cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            CONTAINER_NAME,
            "--network",
            "host",
            "--security-opt=no-new-privileges",
            "--cap-drop=NET_RAW",
            *env_args,
            *volume_args,
            JELLYFIN_IMAGE,
        ]

        CONSOLE.print(f"Pulling Jellyfin image '{JELLYFIN_IMAGE}'")
        await app_manager.update_service(
            service_name,
            state="pulling",
            detail=f"Pulling image {JELLYFIN_IMAGE}",
        )
        pull_process = await asyncio.create_subprocess_exec(
            "docker",
            "pull",
            JELLYFIN_IMAGE,
        )
        pull_rc = await pull_process.wait()
        if pull_rc:
            await app_manager.update_service(
                service_name,
                state="error",
                detail=f"Failed to pull image {JELLYFIN_IMAGE} (exit code {pull_rc})",
            )
            raise RuntimeError(f"Failed to pull Jellyfin image (exit code {pull_rc})")

        CONSOLE.print(f"Starting Jellyfin container '{CONTAINER_NAME}'")
        await _remove_existing_container()
        await app_manager.update_service(
            service_name,
            state="running",
            detail="Jellyfin media server running",
        )
        process = await asyncio.create_subprocess_exec(*docker_cmd)
        jellyfin_host = os.environ.get("JELLYFIN_EXTERNAL_HOST") or (
            f"http://{config.root.self_ip}:{JELLYFIN_PORT}"
            if config.root.self_ip
            else f"http://127.0.0.1:{JELLYFIN_PORT}"
        )
        await slack_client.create_status(
            notice("Jellyfin", "Starting", url=jellyfin_host)
        )
        returncode = await process.wait()

        if returncode:
            await app_manager.update_service(
                service_name,
                state="error",
                detail=f"Jellyfin container exited with code {returncode}",
            )
            raise RuntimeError(f"Jellyfin container exited with code {returncode}")
        await app_manager.update_service(
            service_name,
            state="completed",
            detail="Jellyfin container stopped",
        )

    finally:
        await asyncio.to_thread(stack.close)


def _media_volumes(
    config: BungaloConfig, media_config: MediaServerConfig, stack: ExitStack
) -> list[str]:
    nas_endpoints = _resolve_nas_endpoints(config)
    config_dir, mount_root = _ensure_directories()

    # Clean up any stale mounts from previous runs (similar to NUT PID cleanup)
    _cleanup_stale_mounts(mount_root)

    volume_args: list[str] = [
        "-v",
        f"{config_dir}:/config",
    ]

    transcode_endpoint = nas_endpoints.get(media_config.transcode.endpoint_nickname)
    if not transcode_endpoint:
        raise ValueError(
            f"NAS endpoint '{media_config.transcode.endpoint_nickname}' "
            "referenced by transcode path is not configured"
        )

    transcode_mount_point = mount_root / "transcode"
    transcode_mount_point.mkdir(parents=True, exist_ok=True)

    transcode_password = transcode_endpoint.password.get_secret_value()
    transcode_mount = stack.enter_context(
        mount_smb(
            server=transcode_endpoint.ip_address,
            share=media_config.transcode.drive_name,
            username=transcode_endpoint.username,
            password=transcode_password,
            domain=transcode_endpoint.domain,
            mount_point=transcode_mount_point,
        )
    )

    transcode_relative = media_config.transcode.path.strip("/")
    transcode_local_path = (
        transcode_mount / transcode_relative if transcode_relative else transcode_mount
    )
    transcode_local_path.mkdir(parents=True, exist_ok=True)

    volume_args.extend(
        [
            "-v",
            f"{transcode_local_path}:/cache",
        ]
    )

    for mount in media_config.mounts:
        endpoint = nas_endpoints.get(mount.path.endpoint_nickname)
        if not endpoint:
            raise ValueError(
                f"NAS endpoint '{mount.path.endpoint_nickname}' "
                "referenced by media server mount is not configured"
            )

        password = endpoint.password.get_secret_value()
        mount_point = mount_root / mount.name
        mount_point.mkdir(parents=True, exist_ok=True)

        CONSOLE.print(
            f"Mounting NAS share '{endpoint.nickname}:{mount.path.drive_name}' "
            f"for media mount '{mount.name}'"
        )
        mounted_path = stack.enter_context(
            mount_smb(
                server=endpoint.ip_address,
                share=mount.path.drive_name,
                username=endpoint.username,
                password=password,
                domain=endpoint.domain,
                mount_point=mount_point,
            )
        )

        relative_path = mount.path.path.strip("/")
        local_media_path = (
            mounted_path / relative_path if relative_path else mounted_path
        )
        container_path = mount.container_path or f"/data/{mount.name}"

        if not local_media_path.exists():
            raise FileNotFoundError(
                f"Mounted path '{local_media_path}' does not exist for media mount '{mount.name}'"
            )

        preview_entries: list[str] = []
        try:
            for entry in local_media_path.iterdir():
                preview_entries.append(entry.name)
                if len(preview_entries) == 6:
                    break
        except PermissionError as exc:
            CONSOLE.print(
                f"Warning: Unable to list contents of '{local_media_path}' ({exc}). "
                "Jellyfin mount may be empty inside the container."
            )
        else:
            if not preview_entries:
                CONSOLE.print(
                    f"Warning: Mounted path '{local_media_path}' appears empty. "
                    "Double-check the NAS share and sub-path configuration."
                )
            else:
                preview = ", ".join(preview_entries[:5])
                if len(preview_entries) > 5:
                    preview += ", ..."
                CONSOLE.print(
                    f"Mounted path '{local_media_path}' contains entries: {preview}"
                )

        volume_spec = f"{local_media_path}:{container_path}:ro"
        volume_args.extend(["-v", volume_spec])
        CONSOLE.print(
            f"Exposing '{local_media_path}' to Jellyfin at '{container_path}'"
        )

    return volume_args


PLUGIN = Integration(
    service=Service.JELLYFIN,
    enabled=lambda config: config.media_server is not None,
    start=run_jellyfin,
    ready=lambda _: port_ready(JELLYFIN_PORT),
)
