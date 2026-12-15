import asyncio
import os
import shutil
from contextlib import AsyncExitStack
from importlib import resources
from pathlib import Path

from bungalo import ipc
from bungalo.app_manager import AppManager
from bungalo.config import BungaloConfig
from bungalo.config.config import HomeAssistantConfig
from bungalo.constants import MATTER_PORT, Service
from bungalo.logger import CONSOLE
from bungalo.plugins.base import Helpers, Integration, port_ready
from bungalo.slack import SlackClient, notice

HOME_ASSISTANT_IMAGE = (
    "ghcr.io/home-assistant/home-assistant:2026.12.2"
    "@sha256:03c0f60f78b6957be16883a996aca11ba3b8bb9cdde4110e6f926a85cdcb2c6d"
)
MATTER_SERVER_IMAGE = (
    "ghcr.io/matter-js/python-matter-server:8.1.2"
    "@sha256:6827e352011e2d8c2bde771e446fcf72acc49150ef66bad978816bac1762aad3"
)
CONTAINER_NAME = Service.HOME_ASSISTANT.container_name
MATTER_CONTAINER_NAME = Service.MATTER_SERVER.container_name
DOCKER_READY_TIMEOUT = 60  # seconds


def _get_root() -> Path:
    """Return the root directory for Home Assistant runtime data."""
    return Path(
        os.environ.get("BUNGALO_HOME_ASSISTANT_ROOT", "~/.bungalo/home_assistant")
    ).expanduser()


def _ensure_directories() -> tuple[Path, Path]:
    """
    Ensure the default directory structure required for Home Assistant exists.

    Returns:
        Tuple of (config_dir, matter_data_dir).
    """
    root = _get_root()
    config_dir = root / "config"
    matter_data_dir = root / "matter"
    config_dir.mkdir(parents=True, exist_ok=True)
    matter_data_dir.mkdir(parents=True, exist_ok=True)
    return config_dir, matter_data_dir


def _seed_default_config(config_dir: Path) -> None:
    """
    Copy seed configuration files into the Home Assistant config directory.

    Only writes files that do not already exist, so user customizations
    are never overwritten.
    """
    seed_package = resources.files("bungalo.plugins.home_assistant_seed")

    for item in seed_package.iterdir():
        if not item.name.endswith(".yaml"):
            continue

        dest = config_dir / item.name
        if dest.exists():
            CONSOLE.print(
                f"Skipping seed file '{item.name}' — already exists at '{dest}'"
            )
            continue

        with resources.as_file(item) as src_path:
            shutil.copy2(src_path, dest)
        CONSOLE.print(f"Seeded default config '{item.name}' → '{dest}'")


async def _ensure_docker_ready() -> None:
    """
    Ensure the inner Docker daemon is ready to accept commands.

    The entrypoint script should have already started dockerd, but this provides
    an additional safety check in case home_assistant is run independently.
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


async def _remove_existing_container(name: str) -> None:
    """Best-effort removal of an existing container by name."""
    process = await asyncio.create_subprocess_exec(
        "docker",
        "rm",
        "-f",
        name,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.wait()


async def _pull_image(image: str, service_name: str, app_manager: AppManager) -> None:
    """Pull a Docker image, updating service status."""
    CONSOLE.print(f"Pulling image '{image}'")
    await app_manager.update_service(
        service_name,
        state="pulling",
        detail=f"Pulling image {image}",
    )
    pull_process = await asyncio.create_subprocess_exec(
        "docker",
        "pull",
        image,
    )
    pull_rc = await pull_process.wait()
    if pull_rc:
        await app_manager.update_service(
            service_name,
            state="error",
            detail=f"Failed to pull image {image} (exit code {pull_rc})",
        )
        raise RuntimeError(f"Failed to pull {image} (exit code {pull_rc})")


async def _start_matter_server(matter_data_dir: Path) -> asyncio.subprocess.Process:
    """Launch the Matter Server container and return the process handle."""
    timezone = os.environ.get("TZ", "UTC")

    matter_cmd = [
        "docker",
        "run",
        "--rm",
        "--name",
        MATTER_CONTAINER_NAME,
        "--network",
        "host",
        "--security-opt=no-new-privileges",
        "--cap-drop=NET_RAW",
        "-e",
        f"TZ={timezone}",
        "-v",
        f"{matter_data_dir}:/data",
        MATTER_SERVER_IMAGE,
        # Explicit arguments replace the image's storage defaults.
        "--storage-path",
        "/data",
        "--paa-root-cert-dir",
        "/data/credentials",
        "--listen-address",
        "127.0.0.1",
        "--listen-address",
        "::1",
    ]

    CONSOLE.print(f"Starting Matter Server container '{MATTER_CONTAINER_NAME}'")
    await _remove_existing_container(MATTER_CONTAINER_NAME)
    return await asyncio.create_subprocess_exec(*matter_cmd)


def _home_assistant_command(
    config_dir: Path, ha_config: HomeAssistantConfig, channel: str
) -> list[str]:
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
        "-e",
        f"TZ={os.environ.get('TZ', 'UTC')}",
        "-v",
        f"{config_dir}:/config",
    ]
    if Path("/run/bungalo/bluez/system_bus_socket").is_socket():
        docker_cmd.extend(["-v", "/run/bungalo/bluez:/run/dbus:ro"])
    if ha_config.python_automations:
        component = Path(__file__).with_name("bungalo_automations")
        docker_cmd.extend(
            [
                "-v",
                f"{component}:/config/custom_components/bungalo_automations:ro",
                "-e",
                f"BUNGALO_SLACK_CHANNEL={channel}",
            ]
        )
    docker_cmd.append(HOME_ASSISTANT_IMAGE)
    return docker_cmd


async def _stop_container(name: str, waiter: asyncio.Task[int]) -> None:
    try:
        await _remove_existing_container(name)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def run_home_assistant(config: BungaloConfig) -> None:
    """
    Launch the Home Assistant and Matter Server containers via Docker-in-Docker.

    Both containers share the host network. Only local clients can reach
    the Matter Server WebSocket on port 5580.
    """
    app_manager = AppManager.get()
    service_name = "home_assistant"

    ha_config = config.home_assistant
    AppManager.register_port_check("home_assistant", ha_config.port)

    slack_client = SlackClient.from_config(config.slack, ha_config.slack_channel)
    if not ha_config.enabled:
        raise ValueError("Home Assistant is not enabled in config")

    await _ensure_docker_ready()

    config_dir, matter_data_dir = _ensure_directories()
    _seed_default_config(config_dir)

    # Pull both images
    await _pull_image(MATTER_SERVER_IMAGE, service_name, app_manager)
    await _pull_image(HOME_ASSISTANT_IMAGE, service_name, app_manager)

    cleanup = AsyncExitStack()
    try:
        # Start Matter Server first so it's ready when HA boots
        matter_process = await _start_matter_server(matter_data_dir)
        matter = asyncio.create_task(matter_process.wait())
        cleanup.push_async_callback(_stop_container, MATTER_CONTAINER_NAME, matter)

        docker_cmd = _home_assistant_command(
            config_dir, ha_config, slack_client.channel_id
        )

        CONSOLE.print(f"Starting Home Assistant container '{CONTAINER_NAME}'")
        await _remove_existing_container(CONTAINER_NAME)
        await app_manager.update_service(
            service_name,
            state="running",
            detail="Home Assistant running",
        )
        ha_process = await asyncio.create_subprocess_exec(*docker_cmd)
        assistant = asyncio.create_task(ha_process.wait())
        cleanup.push_async_callback(_stop_container, CONTAINER_NAME, assistant)

        ha_port = ha_config.port
        ha_host = os.environ.get("HOME_ASSISTANT_EXTERNAL_HOST") or (
            f"http://{config.root.self_ip}:{ha_port}"
            if config.root.self_ip
            else f"http://127.0.0.1:{ha_port}"
        )
        await slack_client.create_status(
            notice("Home Assistant", "Starting", url=ha_host)
        )

        done, _ = await asyncio.wait(
            (assistant, matter), return_when=asyncio.FIRST_COMPLETED
        )
        returncode = (assistant if assistant in done else matter).result()
    finally:
        await cleanup.aclose()

    if returncode:
        await app_manager.update_service(
            service_name,
            state="error",
            detail=f"Home Assistant exited with code {returncode}",
        )
        raise RuntimeError(f"Home Assistant exited with code {returncode}")
    await app_manager.update_service(
        service_name,
        state="completed",
        detail="Home Assistant stopped",
    )


async def bluez_proxy():
    directory = ipc.RUN / "bluez"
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


def helpers(_: BungaloConfig) -> Helpers:
    if Path("/run/dbus/system_bus_socket").is_socket():
        yield "BlueZ filter", bluez_proxy


PLUGIN = Integration(
    service=Service.HOME_ASSISTANT,
    companions=(Service.MATTER_SERVER,),
    enabled=lambda config: config.home_assistant.enabled,
    start=run_home_assistant,
    helpers=helpers,
    ready=lambda config: port_ready(config.home_assistant.port)
    and port_ready(MATTER_PORT),
)
